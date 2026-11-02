"""只读版本与 opt 配置指纹。不写 opt，不需要会话或协调码。

编译信息来自同目录的 zero_build_info.json（csproj BeforeBuild 生成，不入库）。
脚本与 opt 文件只报告 sha256 前 12 位。opt 哈希变化由调用方决定是否记入「上次看到」。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path

OPT_FILES = (
    "budget.json",
    "enforcement.json",
    "prices.json",
    "context_chain.json",
    "accept_allow.json",
)
_SEEN_NAME = "opt_seen.json"
_LOCK = threading.Lock()
_DEFAULT_ENFORCEMENT = {"default": "warn"}


def _sha12(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()[:12]


def _fold(path: Path) -> str:
    try:
        text = str(path.resolve())
    except OSError:
        text = os.path.abspath(os.fspath(path))
    return os.path.normcase(os.path.normpath(text))


def is_opt_protected(path, data_root=None) -> bool:
    """规范化后判断路径是否落在 ZERO-Data/liantiao/opt（大小写不敏感，折叠 ..）。

    data_root 给出时，同时保护 <数据根>/liantiao/opt，即使根目录不叫 ZERO-Data。
    """
    folded = _fold(Path(path))
    sep = os.sep
    marker = os.path.normcase(f"{sep}zero-data{sep}liantiao{sep}opt")
    index = folded.find(marker)
    if index != -1:
        after = folded[index + len(marker):]
        if after == "" or after.startswith(sep):
            return True
    if data_root is None:
        return False
    opt = Path(data_root) / "liantiao" / "opt"
    opt_folded = _fold(opt)
    return folded == opt_folded or folded.startswith(opt_folded + sep)


def _build_info(base: Path) -> dict:
    unknown = {"build_time": "", "git_commit": "unknown", "git_dirty": None}
    path = base / "zero_build_info.json"
    if not path.is_file():
        return unknown
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return unknown
    if not isinstance(data, dict):
        return unknown
    dirty = data.get("git_dirty")
    return {
        "build_time": str(data.get("build_time") or ""),
        "git_commit": str(data.get("git_commit") or "unknown") or "unknown",
        "git_dirty": dirty if isinstance(dirty, bool) else None,
    }


def _script_hashes(base: Path) -> dict:
    found = {}
    try:
        paths = sorted(base.glob("*.py"), key=lambda item: item.name)
    except OSError:
        return found
    for path in paths:
        if not path.is_file():
            continue
        try:
            found[path.name] = _sha12(path)
        except OSError:
            continue
    return found


def _opt_dir(data_root: Path) -> Path:
    return Path(data_root) / "liantiao" / "opt"


def _opt_hashes(data_root: Path) -> dict:
    folder = _opt_dir(data_root)
    found = {}
    for name in OPT_FILES:
        path = folder / name
        if not path.is_file():
            continue
        try:
            found[name] = _sha12(path)
        except OSError:
            continue
    return found


def _fingerprint(items: dict) -> str:
    blob = "\n".join(f"{name}:{items[name]}" for name in sorted(items))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def _enforcement(data_root: Path) -> tuple[dict, bool]:
    path = _opt_dir(data_root) / "enforcement.json"
    if not path.is_file():
        return dict(_DEFAULT_ENFORCEMENT), True
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return dict(_DEFAULT_ENFORCEMENT), True
    if not isinstance(data, dict):
        return dict(_DEFAULT_ENFORCEMENT), True
    return data, False


def _seen_path(data_root: Path) -> Path:
    return Path(data_root) / "liantiao" / _SEEN_NAME


def _read_seen(path: Path):
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("opt_hash")
    return str(value) if isinstance(value, str) and value else None


def _write_seen(path: Path, opt_hash: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"opt_hash": opt_hash}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _data_root(root) -> Path:
    if root:
        return Path(root)
    try:
        import zero_storage as ZS
        return Path(ZS.default_root())
    except Exception:
        return Path(__file__).resolve().parent


def version_info(data_root=None, scripts_dir=None, record: bool = False) -> dict:
    """build_time、git_commit、脚本哈希、opt 哈希、enforcement。

    record=True 时把本次 opt 哈希记为「上次看到」。与上次不同则 opt_changed 为 true。
    第一次看到只建立基线，不算变化。不创建 opt 下的任何文件。
    """
    root = _data_root(data_root)
    base = Path(scripts_dir) if scripts_dir else Path(__file__).resolve().parent
    build = _build_info(base)
    scripts = _script_hashes(base)
    opt = _opt_hashes(root)
    opt_hash = _fingerprint(opt)
    enforcement, enforcement_default = _enforcement(root)
    changed = False
    if record:
        with _LOCK:
            seen = _seen_path(root)
            previous = _read_seen(seen)
            changed = previous is not None and previous != opt_hash
            try:
                _write_seen(seen, opt_hash)
            except OSError:
                pass
    else:
        previous = _read_seen(_seen_path(root))
        changed = previous is not None and previous != opt_hash
    return {
        "ok": True,
        "build_time": build["build_time"],
        "git_commit": build["git_commit"],
        "git_dirty": build["git_dirty"],
        "scripts": scripts,
        "opt": opt,
        "opt_hash": opt_hash,
        "opt_changed": changed,
        "enforcement": enforcement,
        "enforcement_default": enforcement_default,
    }
