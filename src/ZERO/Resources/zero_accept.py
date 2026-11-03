"""验收命令的独立重跑。只接受 argv，不经 shell，不调用模型。

白名单默认：dotnet、python、pytest、git 的 status/diff/log/show、node、npm test。
可在 <数据根>/liantiao/opt/accept_allow.json 用 {"allow":[{"program":"python"}, ...]} 替换。
<数据根>/liantiao/opt/enforcement.json：
  accept_cmd = reject（默认）| warn | off
  accept_cmd_required = warn（默认）| reject | off
超时默认 300 秒，最大 900 秒。超过上限一律拒绝。
执行时用 git archive <commit> 导出到 %TEMP%/zero_accept/<tid>/<新目录>，不删除旧目录。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from io import BytesIO
from pathlib import Path

import zero_task_runtime as TR

TAIL = 4000
DEFAULT_TIMEOUT = 300
MAX_TIMEOUT = 900
_NOWIN = 0x08000000
_SHELL_RX = re.compile(r"[|&;<>`\n\r]|\$\(")
_COMMIT_RX = re.compile(r"[0-9a-fA-F]{7,64}")
_TID_RX = re.compile(r"[A-Za-z0-9._-]{1,80}")
_DRIVE_RX = re.compile(r"^[A-Za-z]:")

_DEFAULT_ALLOW = (
    {"program": "dotnet"},
    {"program": "python"},
    {"program": "pytest"},
    {"program": "node"},
    {"program": "git", "subcommands": ["status", "diff", "log", "show"]},
    {"program": "npm", "subcommands": ["test"]},
)
_GIT_HINT = "git 只允许只读子命令 status、diff、log、show"
_NPM_HINT = "npm 只允许 npm test"
_SHELL_HINT = "验收命令含有管道、重定向或连接符"
_LIST_HINT = "验收命令必须是 argv 列表，不能是 shell 字符串"
_MISSING_HINT = "未提供验收命令，本批只告警"
_KEEP_ENV = {
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "SYSTEMDRIVE", "APPDATA", "LOCALAPPDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "PUBLIC", "OS",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE",
}

_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}


def _tid_lock(tid: str) -> threading.Lock:
    with _GUARD:
        lock = _LOCKS.get(tid)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[tid] = lock
        return lock


def _ns() -> dict:
    try:
        import zero_liantiao as LT
        return LT.NS or {}
    except Exception:
        return {}


def data_root() -> Path | None:
    """数据根。没有 ZERO_DATA_ROOT / DATA_ROOT / STORAGE 时不猜源码目录。"""
    env = str(os.environ.get("ZERO_DATA_ROOT") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    ns = _ns()
    raw = ns.get("DATA_ROOT")
    if raw:
        return Path(str(raw)).expanduser().resolve()
    storage = ns.get("STORAGE")
    root = getattr(storage, "root", None) if storage is not None else None
    if root:
        return Path(str(root)).resolve()
    return None


def _opt_file(name: str) -> Path | None:
    root = data_root()
    if root is None:
        return None
    return root / "liantiao" / "opt" / name


def _read_json(path: Path | None) -> dict | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def enforcement_mode() -> str:
    """违规时怎么处理。缺文件或取值非法时拒绝。"""
    data = _read_json(_opt_file("enforcement.json")) or {}
    mode = str(data.get("accept_cmd") or "").strip().lower()
    if mode in ("reject", "warn", "off"):
        return mode
    return "reject"


def required_mode() -> str:
    """缺验收命令时怎么处理。本批默认只告警。"""
    data = _read_json(_opt_file("enforcement.json")) or {}
    mode = str(data.get("accept_cmd_required") or "").strip().lower()
    if mode in ("reject", "warn", "off"):
        return mode
    return "warn"


def _compile_allow(items) -> dict:
    out: dict[str, set[str] | None] = {}
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("program") or "").strip().lower()
        if not name or not re.fullmatch(r"[a-z0-9_.+-]+", name):
            continue
        subs = item.get("subcommands")
        if subs is None:
            out[name] = None
            continue
        if not isinstance(subs, list):
            continue
        out[name] = {str(one).strip() for one in subs if str(one).strip()}
    return out


def allowlist() -> dict:
    data = _read_json(_opt_file("accept_allow.json"))
    if isinstance(data, dict) and isinstance(data.get("allow"), list):
        return _compile_allow(data["allow"])
    return _compile_allow(list(_DEFAULT_ALLOW))


def _decision(action: str, reason: str, argv, timeout: int, runnable: bool, warning: str, block: str = "") -> dict:
    return {
        "action": action,
        "reason": reason,
        "warning": warning,
        "argv": argv,
        "timeout": int(timeout),
        "runnable": bool(runnable),
        "block": block,
    }


def _coerce_timeout(raw) -> tuple[int, str]:
    if raw is None or raw == "" or raw == 0 or raw == "0":
        return DEFAULT_TIMEOUT, ""
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT, "超时无效"
    if number < 1:
        return number, "超时至少 1 秒"
    if number > MAX_TIMEOUT:
        return number, "超时不能超过 900 秒"
    return number, ""


def parse_argv(raw) -> tuple[str, list | None, str]:
    """返回 missing / bad / ok。空列表和空字符串都算缺失。"""
    if raw is None:
        return "missing", None, ""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return "missing", None, ""
        if not text.startswith("["):
            return "bad", None, _LIST_HINT
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return "bad", None, _LIST_HINT
    if isinstance(raw, tuple):
        raw = list(raw)
    if not isinstance(raw, list):
        return "bad", None, _LIST_HINT
    if not raw:
        return "missing", None, ""
    argv = []
    for item in raw:
        if not isinstance(item, str):
            return "bad", None, "验收命令的每一项都必须是字符串"
        argv.append(item)
    if not argv[0].strip():
        return "bad", None, _LIST_HINT
    return "ok", argv, ""


def _shell_error(argv: list) -> str:
    for arg in argv:
        if _SHELL_RX.search(arg):
            return _SHELL_HINT
    return ""


def _prog_name(argv0: str) -> str:
    name = Path(str(argv0)).name.lower()
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


def _has_dotdot(piece: str) -> bool:
    return ".." in re.split(r"[\\/]", piece)


def _is_abs(piece: str) -> bool:
    if piece.startswith("~"):
        piece = str(Path(piece).expanduser())
    if piece.startswith("\\\\") or piece.startswith("/") or piece.startswith("\\"):
        return True
    if _DRIVE_RX.match(piece):
        return True
    return Path(piece).is_absolute()


def _within(root: Path, candidate: Path) -> bool:
    try:
        base = root.resolve()
        target = candidate.resolve()
        target.relative_to(base)
        return True
    except (OSError, ValueError):
        return False


def _pieces(arg: str) -> list[str]:
    if arg.startswith("-"):
        if "=" in arg:
            return [arg.split("=", 1)[1]]
        return []
    return [arg]


def _normalize_paths(argv: list, workdir) -> tuple[list, str]:
    root = Path(str(workdir or "")).expanduser() if str(workdir or "").strip() else None
    out = []
    for arg in argv:
        pieces = _pieces(arg)
        if not pieces:
            out.append(arg)
            continue
        piece = pieces[0]
        expanded = str(Path(piece).expanduser()) if piece.startswith("~") else piece
        if _has_dotdot(expanded):
            return argv, "路径含有 .."
        slash = "/" in expanded or "\\" in expanded
        absolute = _is_abs(expanded)
        if not absolute and not slash:
            out.append(arg)
            continue
        if root is None:
            return argv, "路径越出工作区"
        candidate = Path(expanded) if absolute else (root / expanded)
        if not _within(root, candidate):
            return argv, "路径越出工作区"
        if absolute:
            rel = candidate.resolve().relative_to(root.resolve())
            text = "." if str(rel) == "." else str(rel)
            if arg.startswith("-") and "=" in arg:
                key = arg.split("=", 1)[0]
                out.append(key + "=" + text)
            else:
                out.append(text)
            continue
        out.append(arg)
    return out, ""


def _program_error(argv: list, allow: dict) -> str:
    if not argv:
        return _LIST_HINT
    name = _prog_name(argv[0])
    if name not in allow:
        return "程序不在验收白名单内"
    subs = allow[name]
    if subs is None:
        return ""
    if len(argv) < 2 or argv[1].startswith("-") or argv[1] not in subs:
        if name == "git":
            return _GIT_HINT
        if name == "npm":
            return _NPM_HINT
        return f"{name} 子命令不在白名单内"
    return ""


def gate(raw, workdir, timeout=0) -> dict:
    """派单前检查。action 为 reject / warn / ok / skip。"""
    seconds, terr = _coerce_timeout(timeout)
    if terr:
        return _decision("reject", terr, None, DEFAULT_TIMEOUT, False, "", terr)
    kind, argv, err = parse_argv(raw)
    if kind == "missing":
        mode = required_mode()
        if mode == "off":
            return _decision("skip", "", None, seconds, False, "")
        if mode == "reject":
            return _decision("reject", "缺少验收命令", None, seconds, False, "", "缺少验收命令")
        return _decision("warn", "", None, seconds, False, _MISSING_HINT)
    shell_err = _shell_error(argv or [])
    path_err = ""
    norm = list(argv or [])
    if not shell_err:
        norm, path_err = _normalize_paths(norm, workdir)
    prog_err = ""
    if not shell_err and not path_err:
        prog_err = _program_error(norm, allowlist())
    reason = err or shell_err or path_err or prog_err
    runnable = not shell_err and not path_err and bool(norm)
    block = reason if (shell_err or path_err or err) else ""
    if not reason:
        return _decision("ok", "", norm, seconds, True, "")
    policy = enforcement_mode()
    if policy == "off":
        # off 放行派单，但仍不经 shell，路径仍不能越出副本。
        return _decision("ok", "", norm, seconds, runnable and not bool(block), "")
    if policy == "warn":
        stored = norm if not err else None
        can_run = runnable and not block
        return _decision("warn", reason, stored, seconds, can_run, reason, "" if can_run else reason)
    return _decision("reject", reason, None, seconds, False, "", reason)


def _safe_tid(tid: str) -> str:
    text = str(tid or "").strip()
    if not _TID_RX.fullmatch(text) or text in (".", ".."):
        raise ValueError("任务编号无效")
    return text


def _task_path(tid: str) -> Path | None:
    root = data_root()
    if root is None:
        return None
    return root / "liantiao" / "opt" / "tasks" / f"{_safe_tid(tid)}.json"


def _read_doc(tid: str) -> dict:
    path = _task_path(tid)
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_doc(tid: str, doc: dict) -> None:
    path = _task_path(tid)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def persist(tid: str, decision: dict) -> None:
    if not tid or not isinstance(decision, dict) or decision.get("action") == "skip":
        return
    if data_root() is None:
        return
    try:
        safe = _safe_tid(tid)
    except ValueError:
        return
    with _tid_lock(safe):
        doc = _read_doc(safe)
        doc["task_id"] = safe
        doc["accept_cmd"] = decision.get("argv")
        doc["accept_timeout"] = int(decision.get("timeout") or DEFAULT_TIMEOUT)
        doc["runnable"] = bool(decision.get("runnable"))
        doc["accept_warning"] = str(decision.get("warning") or "")
        doc["accept_block"] = str(decision.get("block") or "")
        _write_doc(safe, doc)


def summary(tid: str) -> dict | None:
    """任务视图用的短摘要，不含输出尾部。"""
    try:
        doc = _read_doc(tid)
    except ValueError:
        return None
    verify = doc.get("verify")
    if not isinstance(verify, dict):
        return None
    return {key: verify.get(key) for key in ("rc", "passed", "duration_s", "commit", "ts")}


def _public(result: dict) -> dict:
    tails = result.get("tails") if isinstance(result.get("tails"), dict) else {}
    rc = result.get("rc")
    try:
        rc = int(rc)
    except (TypeError, ValueError):
        rc = -1
    try:
        duration = round(float(result.get("duration_s") or 0), 3)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "rc": rc,
        "passed": bool(result.get("passed")),
        "duration_s": duration,
        "commit": str(result.get("commit") or ""),
        "ts": result.get("ts"),
        "tails": {
            "stdout": str(tails.get("stdout") or "")[-TAIL:],
            "stderr": str(tails.get("stderr") or "")[-TAIL:],
        },
        "timed_out": bool(result.get("timed_out")),
    }


def _failed(reason: str, commit: str = "", export_dir: str = "") -> dict:
    return {
        "rc": -1,
        "passed": False,
        "duration_s": 0.0,
        "commit": commit,
        "ts": time.time(),
        "tails": {"stdout": "", "stderr": str(reason or "")[-TAIL:]},
        "timed_out": False,
        "export_dir": export_dir,
        "reason": str(reason or ""),
    }


def _flags() -> int:
    return _NOWIN if os.name == "nt" else 0


def _git_bin() -> str:
    found = shutil.which("git")
    if found:
        return found
    env = str(os.environ.get("ZERO_GIT_EXE") or "").strip()
    if env:
        return env
    return TR.ensure_git()


def _git(repo: Path, args: list, timeout: float = 120, binary: bool = False):
    proc = subprocess.run(
        [_git_bin(), "-C", str(repo), *args],
        capture_output=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=_flags(),
    )
    if binary:
        return proc.returncode, proc.stdout, proc.stderr
    return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")


def _head(worktree) -> tuple[str, Path | None, str]:
    wt = Path(str(worktree or ""))
    if not wt.is_dir():
        return "", None, "工作区不存在"
    try:
        code, top, _err = _git(wt, ["rev-parse", "--show-toplevel"])
    except (OSError, subprocess.TimeoutExpired):
        return "", None, "无法读取验收提交"
    if code != 0 or not top.strip():
        return "", None, "无法读取验收提交"
    repo = Path(top.strip())
    try:
        code, commit, _err = _git(repo, ["rev-parse", "HEAD"])
    except (OSError, subprocess.TimeoutExpired):
        return "", repo, "无法读取验收提交"
    commit = commit.strip()
    if code != 0 or not _COMMIT_RX.fullmatch(commit):
        return "", repo, "无法读取验收提交"
    return commit, repo, ""


def _new_export(tid: str) -> Path:
    stamp = time.strftime("%Y%m%d%H%M%S")
    dest = Path(tempfile.gettempdir()) / "zero_accept" / _safe_tid(tid) / f"{stamp}-{os.getpid()}-{secrets.token_hex(4)}"
    dest.mkdir(parents=True, exist_ok=False)
    return dest


def _extract_archive(blob: bytes, dest: Path) -> None:
    if len(blob) > 256 * 1024 * 1024:
        raise RuntimeError("验收导出过大")
    root = dest.resolve()
    with zipfile.ZipFile(BytesIO(blob)) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or name.startswith("../") or "/../" in f"/{name}":
                raise RuntimeError("导出路径越界")
            target = (dest / info.filename).resolve()
            if target != root and root not in target.parents:
                raise RuntimeError("导出路径越界")
        zf.extractall(dest)
    for path in dest.rglob("*"):
        if not path.is_symlink():
            continue
        try:
            got = path.resolve()
        except OSError as exc:
            raise RuntimeError("导出包含无法解析的链接") from exc
        if got != root and root not in got.parents:
            raise RuntimeError("导出链接越出副本")


def _child_env() -> dict:
    """只留运行解释器所需的环境。不传模型密钥，避免验收重跑消耗 token。"""
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in _KEEP_ENV or upper.startswith("PROCESSOR_"):
            env[upper] = value
    scripts = str(Path(sys.executable).resolve().parent)
    env["PATH"] = scripts + os.pathsep + env.get("PATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["ZERO_ACCEPT"] = "1"
    env["ZERO_ACCEPT_NO_MODEL"] = "1"
    return env


def _kill_pid(pid: int) -> None:
    if not pid or pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=15,
                creationflags=_NOWIN,
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        return
    try:
        os.kill(pid, 9)
    except OSError:
        return


def _tail(blob: bytes) -> str:
    return blob.decode("utf-8", "replace")[-TAIL:]


def _run_process(argv: list, cwd: Path, timeout: int) -> dict:
    started = time.monotonic()
    proc = subprocess.Popen(
        list(argv),
        cwd=str(cwd),
        shell=False,
        env=_child_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_flags(),
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
        rc = int(proc.returncode if proc.returncode is not None else -1)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        _kill_pid(proc.pid)
        out = exc.stdout or b""
        err = exc.stderr or b""
        try:
            out2, err2 = proc.communicate(timeout=10)
            out = out2 or out
            err = err2 or err
        except subprocess.TimeoutExpired:
            proc.kill()
            out = out or b""
            err = err or b""
        rc = 124
    duration = round(max(0.0, time.monotonic() - started), 3)
    stderr = _tail(err or b"")
    if timed_out and "验收命令超时" not in stderr:
        stderr = (stderr + "\n验收命令超时")[-TAIL:]
    return {
        "rc": rc,
        "passed": rc == 0 and not timed_out,
        "duration_s": duration,
        "tails": {"stdout": _tail(out or b""), "stderr": stderr},
        "timed_out": timed_out,
        "ts": time.time(),
    }


def _cwd_for(repo: Path, worktree: Path, dest: Path) -> Path:
    try:
        rel = Path(os.path.relpath(worktree.resolve(), repo.resolve()))
    except ValueError:
        rel = Path(".")
    if str(rel) in (".", ""):
        return dest
    cwd = dest / rel
    return cwd if cwd.is_dir() else dest


def run_archived(tid: str, worktree, argv, timeout=DEFAULT_TIMEOUT) -> dict:
    """导出 commit 后在副本里执行。每次新建子目录，不删除旧的。"""
    try:
        safe = _safe_tid(tid)
    except ValueError as exc:
        return _failed(str(exc))
    kind, parsed, err = parse_argv(argv)
    if kind != "ok" or not parsed:
        return _failed(err or _LIST_HINT)
    shell_err = _shell_error(parsed)
    if shell_err:
        return _failed(shell_err)
    seconds, terr = _coerce_timeout(timeout)
    if terr:
        seconds = min(MAX_TIMEOUT, max(1, seconds if isinstance(seconds, int) and seconds > 0 else DEFAULT_TIMEOUT))
        if timeout not in (None, "", 0, "0"):
            try:
                asked = int(timeout)
            except (TypeError, ValueError):
                asked = MAX_TIMEOUT + 1
            if asked > MAX_TIMEOUT or asked < 1:
                return _failed(terr)
    commit, repo, why = _head(worktree)
    if why or repo is None:
        return _failed(why or "无法读取验收提交", commit)
    try:
        code, blob, err_b = _git(repo, ["archive", "--format=zip", commit], binary=True)
    except (OSError, subprocess.TimeoutExpired):
        return _failed("无法导出验收提交", commit)
    if code != 0 or not blob:
        text = (err_b or b"").decode("utf-8", "replace")[-300:]
        return _failed(text or "无法导出验收提交", commit)
    try:
        dest = _new_export(safe)
        _extract_archive(blob, dest)
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as exc:
        return _failed(f"无法导出验收提交：{exc}", commit)
    cwd = _cwd_for(repo, Path(str(worktree)), dest)
    norm, path_err = _normalize_paths(parsed, cwd)
    if path_err:
        return _failed(path_err, commit, str(dest))
    if enforcement_mode() == "reject":
        prog_err = _program_error(norm, allowlist())
        if prog_err:
            return _failed(prog_err, commit, str(dest))
    ran = _run_process(norm, cwd, seconds)
    ran["commit"] = commit
    ran["export_dir"] = str(dest)
    ran["reason"] = "" if ran["passed"] else (ran["tails"]["stderr"] or f"退出码 {ran['rc']}")
    return ran


def _remember(tid: str, result: dict) -> dict:
    public = _public(result)
    root = data_root()
    if root is None:
        return public
    export_dir = str(result.get("export_dir") or "")
    with _tid_lock(_safe_tid(tid)):
        doc = _read_doc(tid)
        doc["task_id"] = _safe_tid(tid)
        doc["verify"] = public
        if export_dir:
            doc["export_dir"] = export_dir
            exports = doc.get("exports")
            if not isinstance(exports, list):
                exports = []
            if export_dir not in exports:
                exports.append(export_dir)
            doc["exports"] = exports
        _write_doc(tid, doc)
    return public


def _cell(row, key: str, default=""):
    """sqlite3.Row 没有 dict.get。两种行都按列名取。"""
    if not row:
        return default
    try:
        value = row[key]
    except Exception:
        getter = getattr(row, "get", None)
        value = getter(key, default) if callable(getter) else default
    return default if value is None else value


def auto_once(row) -> dict | None:
    """DONE 之后自动重跑一次。没有验收命令则不跑。"""
    tid = str(_cell(row, "id") or "").strip()
    if not tid:
        return None
    try:
        safe = _safe_tid(tid)
    except ValueError:
        return None
    with _tid_lock(safe):
        doc = _read_doc(safe)
        if doc.get("auto_verified"):
            verify = doc.get("verify")
            return verify if isinstance(verify, dict) else None
        argv = doc.get("accept_cmd")
        block = str(doc.get("accept_block") or "")
        runnable = bool(doc.get("runnable"))
        timeout = doc.get("accept_timeout") or DEFAULT_TIMEOUT
        if not argv and not block:
            return None
        doc["auto_verified"] = True
        _write_doc(safe, doc)
    worktree = str(_cell(row, "worktree") or "")
    if not argv or not runnable:
        result = _failed(block or "验收命令不能执行")
    else:
        try:
            result = run_archived(safe, worktree, argv, timeout)
        except Exception as exc:
            result = _failed(f"验收重跑失败：{type(exc).__name__}")
    return _remember(safe, result)


def rerun(row) -> dict:
    """手动重跑。返回 verify 结构；缺少命令时拒绝。"""
    tid = str(_cell(row, "id") or "").strip()
    try:
        safe = _safe_tid(tid)
    except ValueError:
        return {"ok": False, "code": "BAD_ARGUMENT", "reason": "任务编号无效", "detail": tid}
    doc = _read_doc(safe)
    argv = doc.get("accept_cmd")
    if not argv:
        reason = str(doc.get("accept_block") or "缺少验收命令")
        return {"ok": False, "code": "ACCEPT_CMD_REJECTED", "reason": reason, "detail": safe}
    worktree = str(_cell(row, "worktree") or "")
    if not doc.get("runnable", True):
        result = _failed(str(doc.get("accept_block") or "验收命令不能执行"))
    else:
        try:
            result = run_archived(safe, worktree, argv, doc.get("accept_timeout") or DEFAULT_TIMEOUT)
        except Exception as exc:
            result = _failed(f"验收重跑失败：{type(exc).__name__}")
    public = _remember(safe, result)
    return {"ok": True, "task_id": safe, "verify": public, "export_dir": str(result.get("export_dir") or "")}
