"""ZERO-owned Git preparation and task result bridge; no model or remote Git login needed."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

_GIT_LOCK = threading.RLock()
_WINDOWS = os.name == "nt"
_MAX_ARCHIVE = 256 * 1024 * 1024
_MAX_UNPACKED = 1024 * 1024 * 1024
# Verified against the upstream immutable release notes (2026-10-26).
# https://github.com/git-for-windows/git/releases/tag/v2.56.0.windows.4
_PINNED_GIT = {
    "64-bit": "e3bf78351fe777fba47ddee5950082f8a98bb0f02604fdc7ba3ee2cb68ffa877",
    "arm64": "70f7649f78088c1db1d2f3571ca46a04d5bef06e4e9d56d8ed7f9829e8c6c4db",
}
_DEFAULT_EXCLUDES = (
    ".env", ".env.*", "!.env.example", "*.pem", "*.key", "*.pfx", "*.p12",
    "node_modules/", ".venv/", "venv/", "__pycache__/", ".pytest_cache/",
    ".vs/", "bin/", "obj/", ".mcp_jobs/", "*.log", "*.tmp",
    ".grok/",
)


def _usable(exe) -> bool:
    try:
        r = subprocess.run([str(exe), "--version"], capture_output=True, timeout=10,
                           creationflags=0x08000000 if _WINDOWS else 0)
        return r.returncode == 0 and r.stdout.startswith(b"git version ")
    except (OSError, subprocess.TimeoutExpired):
        return False


def _extract_git(archive: Path, destination: Path) -> None:
    with zipfile.ZipFile(archive) as z:
        if sum(i.file_size for i in z.infolist()) > _MAX_UNPACKED:
            raise RuntimeError("便携 Git 解压大小异常")
        for item in z.infolist():
            target = (destination / item.filename).resolve()
            if not target.is_relative_to(destination.resolve()) or ((item.external_attr >> 16) & 0o170000) == 0o120000:
                raise RuntimeError("便携 Git 压缩包路径异常")
        z.extractall(destination)


def ensure_git(runtime: Path | None = None) -> str:
    """Use system Git first, otherwise provision verified official MinGit only inside ZERO."""
    root = (Path(os.environ["ZERO_DATA_ROOT"]) / "tools" / "git") if runtime is None and os.environ.get("ZERO_DATA_ROOT") else ((runtime or Path(__file__).resolve().parent) / "tools" / "git")
    with _GIT_LOCK:
        candidates = [os.environ.get("ZERO_GIT_EXE"), shutil.which("git"), root / "cmd" / "git.exe"]
        if _WINDOWS:
            for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
                base = os.environ.get(env)
                if base:
                    candidates.append(Path(base) / ("Programs/Git/cmd/git.exe" if env == "LOCALAPPDATA" else "Git/cmd/git.exe"))
        for exe in candidates:
            if exe and _usable(exe):
                return str(exe)
        if not _WINDOWS:
            raise RuntimeError("未找到 Git；请安装 Git 或设置 ZERO_GIT_EXE")
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "64-bit"
        req = urllib.request.Request("https://api.github.com/repos/git-for-windows/git/releases/latest",
                                     headers={"User-Agent": "ZERO", "Accept": "application/vnd.github+json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                release = json.loads(response.read(4 * 1024 * 1024))
            assets = [a for a in release.get("assets", [])
                      if re.fullmatch(r"MinGit-[0-9][A-Za-z0-9.]*-" + arch + r"\.zip", a.get("name", ""))]
            if len(assets) != 1:
                raise ValueError("missing release asset")
            asset = assets[0]
        except (OSError, ValueError, AttributeError):
            # Anonymous API limits must not turn local setup into a login requirement.
            asset = {"digest": "sha256:" + _PINNED_GIT[arch], "browser_download_url":
                     "https://github.com/git-for-windows/git/releases/download/v2.56.0.windows.4/"
                     + "MinGit-2.56.0.4-" + arch + ".zip"}
        digest = str(asset.get("digest") or "")
        url = str(asset.get("browser_download_url") or "")
        if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest) or not url.startswith("https://github.com/git-for-windows/git/releases/download/"):
            raise RuntimeError("官方 MinGit 缺少 SHA256 校验信息，未安装")
        root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="git-install-", dir=root.parent) as temp:
            temp = Path(temp)
            archive = temp / "git.zip"
            sha, size = hashlib.sha256(), 0
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "ZERO"}), timeout=60) as response, archive.open("wb") as out:
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > _MAX_ARCHIVE:
                        raise RuntimeError("便携 Git 下载大小异常")
                    sha.update(chunk)
                    out.write(chunk)
            if sha.hexdigest() != digest.split(":", 1)[1].lower():
                raise RuntimeError("便携 Git SHA256 校验失败")
            unpacked = temp / "unpacked"
            unpacked.mkdir()
            _extract_git(archive, unpacked)
            if not _usable(unpacked / "cmd" / "git.exe"):
                raise RuntimeError("便携 Git 无法运行")
            if root.exists():
                raise RuntimeError("已有便携 Git 不可用，请检查 ZERO runtime/tools/git")
            os.replace(unpacked, root)
        return str(root / "cmd" / "git.exe")


def git(exe: str, repo: Path, args: list, *, env=None, data=None, timeout=120):
    result = subprocess.run([exe, "-C", str(repo), *args], input=data, env=env,
                            capture_output=True, timeout=timeout,
                            creationflags=0x08000000 if _WINDOWS else 0)
    return result


def ensure_snapshot_excludes(exe: str, repo: Path) -> None:
    """把快照排除写进仓库本地 exclude。info/exclude 不会进入提交，工作区里的 .grok/ 也不会被 add 带走。"""
    path = None
    result = git(exe, repo, ["rev-parse", "--git-path", "info/exclude"])
    if result.returncode == 0:
        raw = result.stdout.decode("utf-8", "replace").strip()
        if raw:
            candidate = Path(raw)
            path = candidate if candidate.is_absolute() else (repo / candidate).resolve()
    if path is None and (repo / ".git").is_dir():
        path = repo / ".git" / "info" / "exclude"
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    have = set(existing.splitlines())
    missing = [line for line in _DEFAULT_EXCLUDES if line not in have]
    if not missing:
        return
    with path.open("a", encoding="utf-8") as out:
        if existing and not existing.endswith("\n"):
            out.write("\n")
        out.write("# ZERO task snapshots\n" + "\n".join(missing) + "\n")


def prepare_snapshot(workdir: Path, task_id: str, runtime: Path | None = None):
    """Snapshot current nonignored files via a temporary index, preserving user's index/branch."""
    exe = ensure_git(runtime)
    workdir = workdir.resolve()
    with _GIT_LOCK:
        probe = git(exe, workdir, ["rev-parse", "--show-toplevel"])
        created = probe.returncode != 0
        # A portable install inside a development checkout must not inherit that repository.
        configured = Path(os.environ["ZERO_DATA_ROOT"]).resolve() if os.environ.get("ZERO_DATA_ROOT") else None
        # Prefer the nearest ZERO-Data boundary: tests/tasks can create an inner
        # managed tree inside another ZERO-Data (or a containing Git checkout).
        # An inherited ZERO_DATA_ROOT for the outer tree must not hijack its Git snapshot.
        nearest = next((p for p in (workdir, *workdir.parents) if p.name.casefold() == "zero-data"), None)
        boundary = nearest or (configured if configured is not None and workdir.is_relative_to(configured) else None)
        if not created and boundary is not None:
            detected = Path(probe.stdout.decode("utf-8", "replace").strip()).resolve()
            if not detected.is_relative_to(boundary): created = True
        if created:
            if (workdir / ".git").exists():
                raise RuntimeError("现有 Git 元数据不可用，未覆盖")
            result = git(exe, workdir, ["init"])
            if result.returncode:
                raise RuntimeError("无法初始化任务仓库")
            repo = workdir
            for key, value in (("user.name", "ZERO Local Tasks"), ("user.email", "zero@localhost")):
                git(exe, repo, ["config", "--local", key, value])
        else:
            repo = Path(probe.stdout.decode("utf-8", "replace").strip()).resolve()
        parent = git(exe, repo, ["rev-parse", "--verify", "HEAD"])
        head = parent.stdout.decode().strip() if parent.returncode == 0 else ""
        gitdir = git(exe, repo, ["rev-parse", "--absolute-git-dir"])
        if gitdir.returncode:
            raise RuntimeError("无法定位仓库索引目录")
        index_dir = Path(gitdir.stdout.decode("utf-8", "replace").strip())
        fd, index = tempfile.mkstemp(prefix="zero-index-", dir=index_dir)
        os.close(fd)
        os.unlink(index)  # Git requires a missing index or a valid one, not an empty file.
        env = os.environ.copy()
        env.update({"GIT_INDEX_FILE": index, "GIT_AUTHOR_NAME": "ZERO Local Tasks",
                    "GIT_AUTHOR_EMAIL": "zero@localhost", "GIT_COMMITTER_NAME": "ZERO Local Tasks",
                    "GIT_COMMITTER_EMAIL": "zero@localhost"})
        try:
            ensure_snapshot_excludes(exe, repo)
            commands = [["read-tree", head] if head else ["read-tree", "--empty"], ["add", "-A"], ["write-tree"]]
            for args in commands:
                result = git(exe, repo, args, env=env)
                if result.returncode:
                    raise RuntimeError("无法创建当前文件快照：" + args[0])
            tree = result.stdout.decode().strip()
            old_tree = git(exe, repo, ["rev-parse", "HEAD^{tree}"]).stdout.decode().strip() if head else ""
            if tree == old_tree:
                commit = head
            else:
                args = ["commit-tree", tree] + (["-p", head] if head else [])
                result = git(exe, repo, args, env=env, data=("ZERO snapshot " + task_id + "\n").encode())
                if result.returncode:
                    raise RuntimeError("无法创建本地任务快照提交")
                commit = result.stdout.decode().strip()
            if not head:
                result = git(exe, repo, ["update-ref", "HEAD", commit, ""])
                if result.returncode:
                    raise RuntimeError("仓库初始化时 HEAD 已变化，请重试")
                if created:
                    git(exe, repo, ["read-tree", commit])
            return exe, repo, commit, workdir.relative_to(repo)
        finally:
            Path(index).unlink(missing_ok=True)
            Path(index + ".lock").unlink(missing_ok=True)


def atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def bridge(context: Path, status: str = "", report: str = "", changed_files=None, progress: str = "") -> None:
    ctx = json.loads(context.read_text(encoding="utf-8"))
    payload = {k: ctx[k] for k in ("session_id", "task_id", "nonce")}
    if progress:
        payload.update(text=progress[:500], event_id=os.urandom(8).hex())
        atomic_json(Path(ctx["progress_path"]), payload)
        return
    if status not in ("DONE", "FAILED", "BLOCKED"):
        raise ValueError("status 必须是 DONE、FAILED 或 BLOCKED")
    if not report.strip() or len(report) > 100000:
        raise ValueError("报告必须非空且不超过 100000 字符")
    payload.update(status=status, report=report, changed_files=changed_files or [],
                   checksum=hashlib.sha256(report.encode("utf-8")).hexdigest(), completed_at=time.time())
    destination = Path(ctx["result_path"])
    if destination.exists():
        prior = json.loads(destination.read_text(encoding="utf-8"))
        if any(prior.get(k) != payload[k] for k in ("session_id", "task_id", "nonce", "status", "report", "changed_files")):
            raise ValueError("该任务已有不同结果，未覆盖")
        return
    atomic_json(destination, payload)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ZERO task report bridge (local file transport)")
    parser.add_argument("--context", required=True)
    parser.add_argument("--status", choices=("DONE", "FAILED", "BLOCKED"))
    parser.add_argument("--report-file")
    parser.add_argument("--summary", help="Short plain-text report; avoid making a separate report file")
    parser.add_argument("--changed-files", help="JSON array file")
    parser.add_argument("--changed-path", action="append", default=[], help="One changed file path; can be repeated")
    parser.add_argument("--progress")
    args = parser.parse_args(argv)
    try:
        if args.report_file and args.summary:
            raise ValueError("report-file 与 summary 不能同时使用")
        if args.changed_files and args.changed_path:
            raise ValueError("changed-files 与 changed-path 不能同时使用")
        report = Path(args.report_file).read_text(encoding="utf-8-sig") if args.report_file else (args.summary or "")
        files = json.loads(Path(args.changed_files).read_text(encoding="utf-8-sig")) if args.changed_files else list(args.changed_path)
        if not isinstance(files, list):
            raise ValueError("changed-files 必须是 JSON 数组")
        bridge(Path(args.context), args.status or "", report, files, args.progress or "")
    except (OSError, ValueError, KeyError):
        print("ZERO_REPORT_FAILED: 请检查任务上下文、报告文件及参数；未输出凭证")
        return 1
    print("ZERO_PROGRESS_SAVED" if args.progress else "ZERO_REPORT_SAVED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
