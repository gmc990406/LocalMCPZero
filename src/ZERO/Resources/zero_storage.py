"""Central ZERO-Data catalog, fast scanner, and unified automatic GC. No model required."""
from __future__ import annotations
import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import time
import uuid
from pathlib import Path

CATEGORIES = ("system", "runtime", "tools", "work", "temp", "captures", "logs", "deliverables", "backups", "recycle")
EXTRA_CATEGORIES = ("output", "reports", "liantiao", "cache", "library")
PROTECTED = {"system", "runtime", "tools"}
TERMINAL_LIANTIAO_STATES = ("done", "failed", "interrupted", "cancelled")

DEFAULT_GC_POLICY = {
    "enabled": True,
    "interval_minutes": 30,
    "temp_days": 3,
    "captures_days": 7,
    "captures_max_mb": 512,
    "logs_days": 7,
    "recycle_days": 7,
    "empty_session_hours": 24,
    "worktree_days": 7,
    "memory_trash_days": 14,
    "output_days": 14,
    "output_keep_latest": 2,
}
RESERVED_WORK_DIRS = {"sessions", "default", "jobs", "legacy", "maintenance"}
ARCHIVE_EXTS = {".zip", ".7z", ".rar", ".tar", ".gz", ".tgz"}


def default_root():
    if os.environ.get("ZERO_DATA_ROOT"):
        return Path(os.environ["ZERO_DATA_ROOT"]).resolve()
    if os.environ.get("MCP_JOBDIR"):
        return Path(os.environ["MCP_JOBDIR"]).resolve().parent / "ZERO-Data"
    if os.environ.get("MCP_ZERO_EXE"):
        return Path(os.environ["MCP_ZERO_EXE"]).resolve().parent / "ZERO-Data"
    return Path(__file__).resolve().parent.parent


def alive(pid):
    if not pid:
        return False
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.restype = ctypes.c_void_p
            k.CloseHandle.argtypes = [ctypes.c_void_p]
            k.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            h = k.OpenProcess(0x1000, False, int(pid))
            if not h:
                return False
            code = ctypes.c_ulong()
            try:
                return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
            finally:
                k.CloseHandle(h)
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def reparse(path):
    try:
        s = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s, "st_file_attributes", 0) & 0x400)


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def measure(path, *, cache: dict[str, dict] | None = None):
    """Fast iterative os.scandir measurement without following symlinks or junctions."""
    key = _norm(path)
    if cache is not None and key in cache:
        return dict(cache[key])
    try:
        s = os.lstat(path)
    except OSError:
        res = {"bytes": 0, "files": 0, "modified": 0.0, "links": False}
        if cache is not None:
            cache[key] = res
        return dict(res)
    if stat.S_ISLNK(s.st_mode) or bool(getattr(s, "st_file_attributes", 0) & 0x400):
        res = {"bytes": 0, "files": 0, "modified": s.st_mtime, "links": True}
        if cache is not None:
            cache[key] = res
        return dict(res)
    if not stat.S_ISDIR(s.st_mode):
        res = {"bytes": s.st_size, "files": 1, "modified": s.st_mtime, "links": False}
        if cache is not None:
            cache[key] = res
        return dict(res)

    count = size = 0
    newest = s.st_mtime
    links = False
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
                            links = True
                            continue
                        if st.st_mtime > newest:
                            newest = st.st_mtime
                        if stat.S_ISDIR(st.st_mode):
                            stack.append(entry.path)
                        else:
                            count += 1
                            size += st.st_size
                    except OSError:
                        continue
        except OSError:
            continue
    res = {"bytes": size, "files": count, "modified": newest, "links": links}
    if cache is not None:
        cache[key] = res
    return dict(res)


def _measure_tree(root_dir: Path, max_cache_depth: int = 5) -> dict[str, dict]:
    """Single-pass bottom-up os.scandir traversal populating size/files/mtime/links
    for root_dir and every subdirectory up to max_cache_depth."""
    cache: dict[str, dict] = {}
    root_str = str(root_dir)
    try:
        st0 = os.lstat(root_str)
    except OSError:
        return cache
    if stat.S_ISLNK(st0.st_mode) or bool(getattr(st0, "st_file_attributes", 0) & 0x400) or not stat.S_ISDIR(st0.st_mode):
        cache[_norm(root_str)] = measure(root_dir)
        return cache

    # Iterative DFS post-order so we never hit Python recursion limit.
    # Each frame: [path_str, depth, visited, bytes, files, newest, links, child_keys]
    stack: list[list] = [[root_str, 0, False, 0, 0, st0.st_mtime, False, []]]
    while stack:
        frame = stack[-1]
        cur_path, depth, visited = frame[0], frame[1], frame[2]
        if not visited:
            frame[2] = True
            try:
                with os.scandir(cur_path) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                            if st.st_mtime > frame[5]:
                                frame[5] = st.st_mtime
                            if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
                                frame[6] = True
                                continue
                            if stat.S_ISDIR(st.st_mode):
                                if depth < max_cache_depth:
                                    ck = _norm(entry.path)
                                    frame[7].append(ck)
                                    stack.append([entry.path, depth + 1, False, 0, 0, st.st_mtime, False, []])
                                else:
                                    sub = measure(entry.path)
                                    frame[3] += sub["bytes"]
                                    frame[4] += sub["files"]
                                    if sub["modified"] > frame[5]:
                                        frame[5] = sub["modified"]
                                    if sub["links"]:
                                        frame[6] = True
                            else:
                                frame[3] += st.st_size
                                frame[4] += 1
                                if depth < max_cache_depth:
                                    cache[_norm(entry.path)] = {
                                        "bytes": st.st_size, "files": 1, "modified": st.st_mtime, "links": False
                                    }
                        except OSError:
                            continue
            except OSError:
                pass
        else:
            stack.pop()
            total_b, total_f, newest, links = frame[3], frame[4], frame[5], frame[6]
            for ck in frame[7]:
                sub = cache.get(ck)
                if sub:
                    total_b += sub["bytes"]
                    total_f += sub["files"]
                    if sub["modified"] > newest:
                        newest = sub["modified"]
                    if sub["links"]:
                        links = True
            cache[_norm(cur_path)] = {
                "bytes": total_b, "files": total_f, "modified": newest, "links": links
            }
    return cache


def _remove_path(p: Path) -> None:
    """Safely remove a file or directory tree without following symlinks/junctions."""
    if not p.exists() and not p.is_symlink():
        return
    if reparse(p):
        raise ValueError("不允许清理符号链接或目录联接")
    if p.is_dir():
        def _onerror(func, path, _exc_info):
            with contextlib.suppress(OSError):
                os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                func(path)
        shutil.rmtree(p, onerror=_onerror)
    else:
        try:
            p.unlink()
        except PermissionError:
            with contextlib.suppress(OSError):
                os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            p.unlink()


def _detach_reparse(p: Path) -> None:
    """Remove ONLY a symlink or Windows directory junction shell without touching its target."""
    try:
        p.unlink()
    except (OSError, PermissionError):
        os.rmdir(p)


def _remove_tree_detach_junctions(target: Path, managed_root: Path) -> None:
    """Safely delete an expired managed directory tree, detaching any nested symlinks/junctions
    by removing only the link shell (never traversing or modifying the external target)."""
    t_abs = Path(target).absolute()
    m_abs = Path(managed_root).resolve()
    if not t_abs.is_relative_to(m_abs) or t_abs == m_abs:
        raise ValueError("路径越界，拒绝清理")
    try:
        st0 = os.lstat(t_abs)
    except OSError:
        return
    if stat.S_ISLNK(st0.st_mode) or bool(getattr(st0, "st_file_attributes", 0) & 0x400):
        _detach_reparse(t_abs)
        return
    if not stat.S_ISDIR(st0.st_mode):
        _remove_path(t_abs)
        return

    dirs_to_remove: list[Path] = []
    stack: list[Path] = [t_abs]
    while stack:
        cur = stack.pop()
        dirs_to_remove.append(cur)
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    ep = Path(entry.path)
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        with contextlib.suppress(OSError):
                            _detach_reparse(ep)
                        continue
                    if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
                        # Detach the junction/symlink shell only; NEVER descend into its target!
                        _detach_reparse(ep)
                    elif stat.S_ISDIR(st.st_mode):
                        stack.append(ep)
                    else:
                        try:
                            ep.unlink()
                        except PermissionError:
                            with contextlib.suppress(OSError):
                                os.chmod(ep, stat.S_IWRITE | stat.S_IREAD)
                            ep.unlink()
        except OSError:
            pass

    for d in reversed(dirs_to_remove):
        try:
            d.rmdir()
        except PermissionError:
            with contextlib.suppress(OSError):
                os.chmod(d, stat.S_IWRITE | stat.S_IREAD)
            with contextlib.suppress(OSError):
                d.rmdir()
        except OSError:
            pass


def _archive_series_key(filename: str) -> str:
    """Group versioned release archives (e.g. GeoWorkspaceStudio-v3.6.2-20261106.zip -> geoworkspacestudio.zip)."""
    p = Path(filename)
    stem = p.stem
    stem = re.sub(r"[-_ ]?20\d{6}\b", "", stem)
    stem = re.sub(r"[-_ ]?v\d+(?:\.\d+)*(?:[-_ ][a-z0-9]+)?$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"[-_ ]+$", "", stem).strip().lower()
    return (stem or p.stem.lower()) + p.suffix.lower()


def _normalize_policy(raw: dict | None) -> dict:
    p = dict(DEFAULT_GC_POLICY)
    if isinstance(raw, dict):
        if "enabled" in raw:
            p["enabled"] = bool(raw["enabled"])
        bounds = {
            "interval_minutes": (5, 1440),
            "temp_days": (0, 365),
            "captures_days": (0, 365),
            "captures_max_mb": (32, 102400),
            "logs_days": (0, 365),
            "recycle_days": (0, 365),
            "empty_session_hours": (0, 720),
            "worktree_days": (0, 365),
            "memory_trash_days": (0, 365),
            "output_days": (0, 365),
            "output_keep_latest": (1, 50),
        }
        for k, (lo, hi) in bounds.items():
            if k in raw:
                try:
                    v = int(raw[k])
                    p[k] = max(lo, min(hi, v))
                except (TypeError, ValueError):
                    pass
    return p


class Storage:
    def __init__(self, root=None):
        self.root = Path(root or default_root()).resolve()
        self._scopes = set()
        for name in CATEGORIES:
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.db = self.root / "system/storage.db"
        self.policy_path = self.root / "system/gc_policy.json"
        self.last_gc_path = self.root / "system/gc_last_run.json"
        self.scan_cache_path = self.root / "system/protected_size_cache.json"
        with self.connect() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY,path TEXT NOT NULL,kind TEXT NOT NULL,
              owner TEXT NOT NULL DEFAULT '',task TEXT NOT NULL DEFAULT '',purpose TEXT NOT NULL DEFAULT '',
              retained INTEGER NOT NULL DEFAULT 1,state TEXT NOT NULL DEFAULT 'ready',trash TEXT NOT NULL DEFAULT '',updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY,path TEXT NOT NULL,pid INTEGER NOT NULL,created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,ts REAL NOT NULL,action TEXT NOT NULL,item TEXT NOT NULL,detail TEXT NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS ix_current_path ON items(path) WHERE state='ready';
            """)

    @contextlib.contextmanager
    def connect(self):
        c = sqlite3.connect(self.db, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def event(self, action, item, detail=""):
        with self.connect() as c:
            c.execute("INSERT INTO events(ts,action,item,detail) VALUES(?,?,?,?)", (time.time(), action, item, detail))

    def get_policy(self) -> dict:
        if self.policy_path.is_file():
            try:
                return _normalize_policy(json.loads(self.policy_path.read_text(encoding="utf-8")))
            except Exception:
                pass
        return dict(DEFAULT_GC_POLICY)

    def save_policy(self, patch: dict) -> dict:
        cur = self.get_policy()
        if isinstance(patch, dict):
            cur.update(patch)
        norm = _normalize_policy(cur)
        tmp = self.policy_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(norm, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.policy_path)
        self.event("gc_policy", "system", json.dumps(norm, ensure_ascii=False))
        return {"ok": True, "policy": norm}

    def get_last_gc(self) -> dict | None:
        if self.last_gc_path.is_file():
            try:
                return json.loads(self.last_gc_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return None

    def _save_last_gc(self, report: dict) -> None:
        try:
            tmp = self.last_gc_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.last_gc_path)
        except OSError:
            pass

    def category(self, path):
        p = Path(path).absolute()
        try:
            parts = p.relative_to(self.root).parts
        except ValueError:
            return "external"
        return parts[0] if parts else "root"

    def _is_protected_path(self, path) -> bool:
        p = Path(path).absolute()
        cat = self.category(p)
        if cat in PROTECTED or cat in ("external", "root", "recycle"):
            return True
        # Protect ZERO-Data/liantiao/opt
        try:
            rel = p.relative_to(self.root).parts
            if len(rel) >= 2 and rel[0].casefold() == "liantiao" and rel[1].casefold() == "opt":
                return True
        except ValueError:
            pass
        return False

    def checked(self, path):
        p = Path(path).absolute()
        if not p.is_relative_to(self.root) or p == self.root:
            raise ValueError("路径不在受管理的数据目录内")
        for part in (p, *p.parents):
            if part == self.root:
                break
            if part.exists() and reparse(part):
                raise ValueError("不允许清理符号链接或目录联接")
        if not p.resolve().is_relative_to(self.root):
            raise ValueError("路径越界")
        return p

    def register(self, path, kind="artifact", owner="", task="", purpose="", retain=True):
        p = Path(path).absolute()
        if self._is_protected_path(p):
            retain = True
        item = uuid.uuid4().hex[:20]
        with self.connect() as c:
            c.execute(
                "INSERT INTO items(id,path,kind,owner,task,purpose,retained,updated) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(path) WHERE state='ready' DO UPDATE SET "
                "purpose=CASE WHEN excluded.purpose<>'' THEN excluded.purpose ELSE items.purpose END,"
                "owner=CASE WHEN excluded.owner<>'' THEN excluded.owner ELSE items.owner END,"
                "task=CASE WHEN excluded.task<>'' THEN excluded.task ELSE items.task END,updated=excluded.updated",
                (item, str(p), kind, owner[:100], task[:100], purpose[:500], int(retain), time.time()),
            )
            item = c.execute("SELECT id FROM items WHERE path=? AND state='ready'", (str(p),)).fetchone()[0]
        return item

    def retain(self, item, value):
        row = self.get(item)
        if not value and self._is_protected_path(row["path"]):
            raise ValueError("系统数据、依赖及外部项目受保护")
        with self.connect() as c:
            c.execute("UPDATE items SET retained=?,updated=? WHERE id=?", (int(value), time.time(), item))
        self.event("retain", item, str(bool(value)))
        return {"ok": True, "id": item, "retained": bool(value)}

    def batch_retain(self, ids: list[str], value: bool) -> dict:
        success = 0
        errors = []
        now = time.time()
        with self.connect() as c:
            for item in ids:
                row = c.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone()
                if not row:
                    errors.append({"id": item, "error": "找不到登记的产物"})
                    continue
                if not value and self._is_protected_path(row["path"]):
                    errors.append({"id": item, "path": row["path"], "error": "系统数据、依赖及外部项目受保护"})
                    continue
                c.execute("UPDATE items SET retained=?,updated=? WHERE id=?", (int(value), now, item))
                c.execute("INSERT INTO events(ts,action,item,detail) VALUES(?,?,?,?)", (now, "retain", item, str(bool(value))))
                success += 1
        return {"ok": True, "success": success, "errors": errors, "retained": bool(value)}

    def get(self, item):
        with self.connect() as c:
            row = c.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone()
        if not row:
            raise ValueError("找不到登记的产物")
        return dict(row)

    def lease(self, path, pid):
        key = uuid.uuid4().hex
        with self.connect() as c:
            c.execute("INSERT INTO leases VALUES(?,?,?,?)", (key, str(Path(path).absolute()), int(pid), time.time()))
        return key

    def release(self, key):
        with self.connect() as c:
            c.execute("DELETE FROM leases WHERE id=?", (key,))

    def _active_lease_paths(self) -> list[Path]:
        """Load and prune dead process leases once (avoids N*M SQLite/OpenProcess calls in loops)."""
        paths: list[Path] = []
        host = os.environ.get("ZERO_HOST_PID") or os.environ.get("MCP_HOST_PID")
        if host and alive(host):
            paths.append((self.root / "logs" / "ZERO.log").absolute())
        dead = []
        with self.connect() as c:
            rows = c.execute("SELECT * FROM leases").fetchall()
            for row in rows:
                if not alive(row["pid"]):
                    dead.append((row["id"],))
                else:
                    paths.append(Path(row["path"]).absolute())
            if dead:
                c.executemany("DELETE FROM leases WHERE id=?", dead)
        return paths

    def _is_path_active(self, path, lease_paths: list[Path]) -> bool:
        p = Path(path).absolute()
        for q in lease_paths:
            if q == p or q.is_relative_to(p) or p.is_relative_to(q):
                return True
        return False

    def active(self, path):
        return self._is_path_active(path, self._active_lease_paths())

    def scope(self, owner, task="adhoc", label=""):
        key = hashlib.sha256(str(owner or "unidentified").encode()).hexdigest()[:12]
        safe_task = "".join(x for x in str(task)[:80] if x.isalnum() or x in "-_") or "adhoc"
        p = self.root / "work/sessions" / key / safe_task
        for name in ("scripts", "temp", "downloads", "output", "build", "cache"):
            (p / name).mkdir(parents=True, exist_ok=True)
        if str(p) not in self._scopes:
            # Register only the session root (1 DB row instead of 7 boilerplate rows).
            self.register(p, "task", owner=label or key, task=safe_task, purpose="MCP 会话任务工作目录", retain=True)
            self._scopes.add(str(p))
        return p

    def environment(self, scope):
        p = self.checked(scope)
        env = os.environ.copy()
        env.update(
            ZERO_DATA_ROOT=str(self.root), ZERO_TASK_DIR=str(p), ZERO_OUTPUT_DIR=str(p / "output"),
            TEMP=str(p / "temp"), TMP=str(p / "temp"), TMPDIR=str(p / "temp"),
            PYTHONPYCACHEPREFIX=str(p / "cache/python"), XDG_CACHE_HOME=str(p / "cache"),
            PIP_CACHE_DIR=str(self.root / "tools/cache/pip"), DOTNET_CLI_HOME=str(self.root / "tools/cache/dotnet"),
        )
        env["ZERO_TEST_ARTIFACTS"] = str(p / "output/test-evidence")
        env["ZVFIX_ENV_ROOT"] = str(p / "temp/isolated-tests")
        env["ZERO_BUILD_ROOT"] = str(p / "build")
        env["NPM_CONFIG_CACHE"] = str(self.root / "tools/cache/npm")
        env["YARN_CACHE_FOLDER"] = str(self.root / "tools/cache/yarn")
        env["UV_CACHE_DIR"] = str(self.root / "tools/cache/uv")
        env["ZERO_SCRIPT_DIR"] = str(p / "scripts")
        env["ZERO_DOWNLOAD_DIR"] = str(p / "downloads")
        env["ZERO_BUILD_DIR"] = str(p / "build")
        env["ZERO_CAPTURE_DIR"] = str(self.root / "captures")
        env["NUGET_PACKAGES"] = str(self.root / "tools/cache/nuget/packages")
        env["GRADLE_USER_HOME"] = str(self.root / "tools/cache/gradle")
        env["GOCACHE"] = str(self.root / "tools/cache/go/build")
        env["GOMODCACHE"] = str(self.root / "tools/cache/go/mod")
        env["COMPOSER_CACHE_DIR"] = str(self.root / "tools/cache/composer")
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(self.root / "tools/cache/playwright")
        env["PUPPETEER_CACHE_DIR"] = str(self.root / "tools/cache/puppeteer")
        return env

    def discover_task_outputs(self, limit=400):
        """Discover non-empty task outputs without flooding the DB with empty boilerplate folders."""
        scopes = self.root / "work" / "sessions"
        if not scopes.is_dir():
            return 0
        with self.connect() as c:
            known = {r[0] for r in c.execute("SELECT path FROM items WHERE state='ready'")}
        added = 0
        transient = {"temp", "cache", "build"}

        def has_any_entry(d: Path) -> bool:
            try:
                with os.scandir(d) as it:
                    return next(it, None) is not None
            except OSError:
                return False

        def record(path: Path, bucket: str, owner: str, task: str):
            nonlocal added
            if added >= limit or str(path) in known:
                return
            try:
                if reparse(path):
                    return
            except OSError:
                return
            self.register(
                path, bucket, owner=owner, task=task,
                purpose="MCP 自动发现 · " + ("可重建的中间产物" if bucket in transient else "未分类成果；需人工确认"),
                retain=bucket not in transient,
            )
            known.add(str(path))
            added += 1

        for owner_dir in scopes.iterdir():
            if added >= limit:
                break
            if not owner_dir.is_dir() or reparse(owner_dir):
                continue
            for task_dir in owner_dir.iterdir():
                if added >= limit:
                    break
                if not task_dir.is_dir() or reparse(task_dir):
                    continue
                record(task_dir, "task", owner_dir.name, task_dir.name)
                for bucket in task_dir.iterdir():
                    if added >= limit:
                        break
                    if reparse(bucket):
                        continue
                    classification = bucket.name if bucket.name in {"temp", "cache", "build", "scripts", "downloads", "output"} else "artifact"
                    if classification == "artifact":
                        record(bucket, classification, owner_dir.name, task_dir.name)
                        continue
                    # Only register bucket / children when non-empty to prevent empty-folder bloat
                    if bucket.is_dir() and has_any_entry(bucket):
                        record(bucket, classification, owner_dir.name, task_dir.name)
                        for child in bucket.iterdir():
                            if added >= limit:
                                break
                            if reparse(child):
                                continue
                            record(child, classification, owner_dir.name, task_dir.name)
        return added

    def _protected_category_bytes(self, name: str, ttl_sec: float = 300.0) -> int:
        """Cache protected category sizes (runtime/tools/system) for 5 minutes so scan() stays sub-second."""
        now = time.time()
        cache_data = {}
        if self.scan_cache_path.is_file():
            with contextlib.suppress(Exception):
                cache_data = json.loads(self.scan_cache_path.read_text(encoding="utf-8"))
        entry = cache_data.get(name)
        if isinstance(entry, dict) and (now - float(entry.get("ts", 0))) < ttl_sec:
            return int(entry.get("bytes", 0))
        size = measure(self.root / name)["bytes"]
        cache_data[name] = {"bytes": size, "ts": now}
        with contextlib.suppress(OSError):
            tmp = self.scan_cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache_data), encoding="utf-8")
            os.replace(tmp, self.scan_cache_path)
        return size

    def scan(self, limit: int = 500):
        # Discover visible children across standard & extra categories.
        all_cats = list(CATEGORIES) + [c for c in EXTRA_CATEGORIES if (self.root / c).is_dir()]
        for category in all_cats:
            if category == "recycle":
                continue
            cat_dir = self.root / category
            if not cat_dir.is_dir():
                continue
            for p in cat_dir.iterdir():
                if p.is_symlink():
                    continue
                if category == "work" and p.name == "sessions":
                    continue  # Session subtrees are discovered individually below.
                self.register(
                    p, category,
                    purpose="自动发现；待归类" if category in ("work", "output", "reports") else category,
                    retain=category not in {"temp", "captures", "logs", "cache"},
                )
        self.discover_task_outputs()

        # Single-pass bottom-up measurement per non-protected category so nested DB items are O(1).
        size_cache: dict[str, dict] = {}
        totals: dict[str, int] = {}
        for name in all_cats:
            cat_path = self.root / name
            if not cat_path.is_dir():
                totals[name] = 0
                continue
            if name in PROTECTED:
                b = self._protected_category_bytes(name)
                totals[name] = b
                size_cache[_norm(cat_path)] = {"bytes": b, "files": 0, "modified": 0.0, "links": False}
            else:
                sub_cache = _measure_tree(cat_path, max_cache_depth=5)
                size_cache.update(sub_cache)
                totals[name] = sub_cache.get(_norm(cat_path), {}).get("bytes", 0)

        lease_paths = self._active_lease_paths()
        with self.connect() as c:
            total_items = c.execute("SELECT COUNT(*) FROM items WHERE state IN ('ready','recycled')").fetchone()[0]
            rows = [
                dict(r) for r in c.execute(
                    "SELECT * FROM items WHERE state IN ('ready','recycled') ORDER BY updated DESC LIMIT ?",
                    (max(1, min(2000, int(limit))),),
                )
            ]

        result = []
        missing_ids = []
        for row in rows:
            source = Path(row["trash"]) / "payload" if row["state"] == "recycled" else Path(row["path"])
            if not source.exists():
                if row["state"] == "ready":
                    missing_ids.append((row["id"],))
                continue
            cat = self.category(row["path"])
            if cat in PROTECTED:
                info = size_cache.get(_norm(source)) or {"bytes": 0, "files": 0, "modified": 0.0, "links": False}
            else:
                info = measure(source, cache=size_cache)
            row.update(info)
            row["category"] = cat
            row["active"] = self._is_path_active(row["path"], lease_paths)
            row["display_path"] = str(Path(row["path"]).relative_to(self.root)) if cat != "external" else row["path"]
            row["can_clean"] = (
                not row["retained"]
                and not row["active"]
                and not row["links"]
                and not self._is_protected_path(row["path"])
            )
            result.append(row)

        # Prune stale ready rows whose paths no longer exist on disk.
        if missing_ids:
            with self.connect() as c:
                c.executemany("DELETE FROM items WHERE id=? AND state='ready'", missing_ids)

        return {
            "ok": True,
            "root": str(self.root),
            "categories": totals,
            "bytes": sum(totals.values()),
            "total_items": total_items,
            "items": result,
            "gc_policy": self.get_policy(),
            "gc_last_run": self.get_last_gc(),
        }

    def _is_empty_boilerplate_child(self, child_row) -> bool:
        p = Path(child_row["path"])
        if not p.exists():
            return True
        if p.name not in {"scripts", "downloads", "output"}:
            return False
        if not str(child_row["purpose"] or "").startswith("任务 "):
            return False
        return measure(p)["files"] == 0

    def preview(self, item, action="recycle"):
        row = self.get(item)
        if action not in ("recycle", "restore", "purge"):
            raise ValueError("未知操作")
        p = self.checked(row["path"])
        lease_paths = self._active_lease_paths()
        if action == "recycle":
            if row["state"] != "ready" or row["retained"] or self._is_protected_path(p):
                raise ValueError("产物已保留或属于保护目录")
            if self._is_path_active(p, lease_paths):
                raise ValueError("仍有任务或进程使用该产物")
            # A parent cannot bypass a child's retained/active policy.
            with self.connect() as c:
                children = c.execute("SELECT * FROM items WHERE state='ready'").fetchall()
            for child in children:
                q = Path(child["path"])
                if q != p and q.is_relative_to(p):
                    if self._is_path_active(q, lease_paths):
                        raise ValueError("目录中包含已保留或运行中的子项")
                    if child["retained"] and not self._is_empty_boilerplate_child(child):
                        raise ValueError("目录中包含已保留或运行中的子项")
            source = p
        else:
            if row["state"] != "recycled":
                raise ValueError("该产物不在回收区")
            trash = self.checked(row["trash"])
            if not trash.is_relative_to(self.root / "recycle"):
                raise ValueError("回收路径异常")
            source = trash / "payload"
            if action == "restore" and p.exists():
                raise ValueError("原位置已有文件，未覆盖")
            if self._is_path_active(p, lease_paths):
                raise ValueError("任务仍在使用原位置")
        if not source.exists():
            raise ValueError("文件不存在")
        info = measure(source)
        if info["links"]:
            raise ValueError("包含目录联接，未执行清理")
        token = hashlib.sha256(json.dumps([item, action, row, info], sort_keys=True).encode()).hexdigest()
        return {"ok": True, "id": item, "action": action, "path": str(p), **info, "confirmation": token, "preview": True}

    def change(self, item, action="recycle", confirmation=""):
        preview = self.preview(item, action)
        if not confirmation or confirmation != preview["confirmation"]:
            raise ValueError("请先预览；目录变化后需要重新预览")
        row = self.get(item)
        p = Path(row["path"])
        if action == "recycle":
            trash = self.root / "recycle" / (item + "-" + uuid.uuid4().hex[:8])
            trash.mkdir()
            try:
                os.replace(p, trash / "payload")
            except OSError:
                with contextlib.suppress(OSError):
                    trash.rmdir()
                raise ValueError("文件被占用或无法移动，未清理")
            state = "recycled"
        elif action == "restore":
            trash = Path(row["trash"])
            p.parent.mkdir(parents=True, exist_ok=True)
            os.replace(trash / "payload", p)
            with contextlib.suppress(OSError):
                trash.rmdir()
            state = "ready"
        else:
            trash = Path(row["trash"])
            payload = trash / "payload"
            _remove_path(payload)
            with contextlib.suppress(OSError):
                trash.rmdir()
            state = "purged"
        with self.connect() as c:
            c.execute(
                "UPDATE items SET state=?,trash=?,updated=? WHERE id=?",
                (state, str(trash) if state == "recycled" else "", time.time(), item),
            )
        self.event(action, item, preview["confirmation"])
        return {"ok": True, "id": item, "state": state, "bytes": preview["bytes"]}

    def batch_preview(self, ids: list[str], action: str = "recycle") -> dict:
        approved = []
        errors = []
        for item in ids:
            try:
                res = self.preview(item, action)
                approved.append(res)
            except Exception as exc:
                errors.append({"id": item, "error": str(exc)})
        # Deduplicate nested descendants when parent directory is also selected.
        approved.sort(key=lambda x: len(x["path"]))
        deduped = []
        for cand in approved:
            cp = Path(cand["path"])
            if any(cp != Path(p["path"]) and cp.is_relative_to(Path(p["path"])) for p in deduped):
                continue
            deduped.append(cand)
        return {
            "ok": True,
            "action": action,
            "approved": deduped,
            "errors": errors,
            "bytes": sum(int(x.get("bytes", 0)) for x in deduped),
            "count": len(deduped),
        }

    def batch_change(self, entries: list[dict], action: str = "recycle") -> dict:
        completed = 0
        freed = 0
        errors = []
        for entry in entries:
            item_id = entry.get("id", "")
            token = entry.get("confirmation", "")
            try:
                res = self.change(item_id, action, token)
                completed += 1
                freed += int(res.get("bytes", 0))
            except Exception as exc:
                errors.append({"id": item_id, "error": str(exc)})
        return {"ok": True, "action": action, "completed": completed, "bytes": freed, "errors": errors}

    def cleanup_session(self, scope_path, dry_run: bool = False) -> dict:
        """One-shot cleanup of transient buckets (temp/cache/build) inside a specific session scope."""
        p = self.checked(scope_path)
        lease_paths = self._active_lease_paths()
        cleaned = []
        skipped = []
        freed = 0
        for bucket in ("temp", "cache", "build"):
            bdir = p / bucket
            if not bdir.is_dir() or reparse(bdir):
                continue
            for child in list(bdir.iterdir()):
                if reparse(child):
                    skipped.append({"path": str(child), "reason": "symlink"})
                    continue
                if self._is_path_active(child, lease_paths):
                    skipped.append({"path": str(child), "reason": "active"})
                    continue
                info = measure(child)
                if info["links"]:
                    skipped.append({"path": str(child), "reason": "contains_symlink"})
                    continue
                if not dry_run:
                    try:
                        _remove_path(child)
                    except OSError as exc:
                        skipped.append({"path": str(child), "reason": str(exc)})
                        continue
                freed += info["bytes"]
                cleaned.append({"path": str(child), "bytes": info["bytes"], "files": info["files"]})
        if not dry_run and cleaned:
            self.event("cleanup_session", str(p), f"count={len(cleaned)} bytes={freed}")
        return {"ok": True, "dry_run": bool(dry_run), "scope": str(p), "count": len(cleaned), "bytes": freed, "items": cleaned[:50], "skipped": skipped[:20]}

    # ====================== Unified Automatic GC Engine ======================

    def _gc_empty_sessions(self, now: float, hours: int, lease_paths: list[Path], dry_run: bool) -> dict:
        sessions_root = self.root / "work" / "sessions"
        removed = 0
        if not sessions_root.is_dir() or hours < 0:
            return {"count": 0, "bytes": 0}
        cutoff = now - hours * 3600.0
        removed_prefixes = []
        for owner_dir in list(sessions_root.iterdir()):
            if not owner_dir.is_dir() or reparse(owner_dir):
                continue
            for task_dir in list(owner_dir.iterdir()):
                if not task_dir.is_dir() or reparse(task_dir):
                    continue
                if self._is_path_active(task_dir, lease_paths):
                    continue
                info = measure(task_dir)
                if info["files"] == 0 and not info["links"] and info["modified"] <= cutoff:
                    if not dry_run:
                        try:
                            _remove_path(task_dir)
                            removed_prefixes.append(str(task_dir))
                        except OSError:
                            continue
                    removed += 1
            if not dry_run:
                with contextlib.suppress(OSError):
                    if not any(owner_dir.iterdir()):
                        owner_dir.rmdir()
        if not dry_run and removed_prefixes:
            with self.connect() as c:
                for pref in removed_prefixes:
                    c.execute("DELETE FROM items WHERE path=? OR path LIKE ?", (pref, pref + os.sep + "%"))
        return {"count": removed, "bytes": 0}

    def _gc_transient_files(self, now: float, days: int, lease_paths: list[Path], dry_run: bool) -> dict:
        if days < 0:
            return {"count": 0, "bytes": 0}
        cutoff = now - days * 86400.0
        roots = [self.root / "temp", self.root / "cache"]
        sessions_root = self.root / "work" / "sessions"
        if sessions_root.is_dir():
            for owner_dir in sessions_root.iterdir():
                if not owner_dir.is_dir() or reparse(owner_dir):
                    continue
                for task_dir in owner_dir.iterdir():
                    if not task_dir.is_dir() or reparse(task_dir):
                        continue
                    for bucket in ("temp", "cache", "build"):
                        bd = task_dir / bucket
                        if bd.is_dir() and not reparse(bd):
                            roots.append(bd)
        count = 0
        freed = 0
        for r in roots:
            if not r.is_dir() or reparse(r):
                continue
            for child in list(r.iterdir()):
                if reparse(child) or self._is_path_active(child, lease_paths):
                    continue
                info = measure(child)
                if info["links"]:
                    continue
                if info["modified"] <= cutoff:
                    if not dry_run:
                        try:
                            _remove_path(child)
                        except OSError:
                            continue
                    count += 1
                    freed += info["bytes"]
        return {"count": count, "bytes": freed}

    def _gc_visual_captures(self, now: float, days: int, max_mb: int, lease_paths: list[Path], gov_db: Path | None, dry_run: bool) -> dict:
        count = 0
        freed = 0
        cutoff = now - days * 86400.0 if days >= 0 else 0.0
        cap_bytes = max(32, int(max_mb)) * 1024 * 1024
        protected_files: set[str] = set()

        # 1) Prune tracked visual_observations in governance.db (respecting waiting_user / suspected_disconnected)
        if gov_db and gov_db.is_file():
            try:
                c = sqlite3.connect(gov_db, timeout=10)
                c.row_factory = sqlite3.Row
                try:
                    has_tbl = c.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='visual_observations'"
                    ).fetchone()
                    if has_tbl:
                        rows = c.execute(
                            "SELECT o.id, o.ts, o.capture_file, o.bytes, s.state "
                            "FROM visual_observations o JOIN visual_sessions s ON s.id=o.session_id "
                            "WHERE COALESCE(o.capture_file, '') <> '' AND COALESCE(o.pruned_at, 0) = 0 ORDER BY o.ts"
                        ).fetchall()
                        cap_ui = (self.root / "captures" / "ui").resolve()
                        total = sum(int(r["bytes"] or 0) for r in rows)
                        gone_ids = []
                        for r in rows:
                            f = (cap_ui / r["capture_file"]).resolve()
                            if r["state"] in ("waiting_user", "suspected_disconnected"):
                                protected_files.add(_norm(f))
                                continue
                            if (days >= 0 and float(r["ts"]) <= cutoff) or total > cap_bytes:
                                if cap_ui in f.parents and f.is_file() and not reparse(f):
                                    sz = f.stat().st_size
                                    if not dry_run:
                                        with contextlib.suppress(OSError):
                                            f.unlink()
                                    freed += sz
                                    count += 1
                                total -= int(r["bytes"] or 0)
                                gone_ids.append((now, r["id"]))
                        if not dry_run and gone_ids:
                            with c:
                                c.executemany("UPDATE visual_observations SET pruned_at=? WHERE id=?", gone_ids)
                finally:
                    c.close()
            except sqlite3.Error:
                pass

        # 2) Clean orphaned old files in captures/ and output/visual/
        if days >= 0:
            for base in (self.root / "captures", self.root / "output" / "visual"):
                if not base.is_dir() or reparse(base):
                    continue
                for dirpath, dirnames, filenames in os.walk(base, topdown=False):
                    dp = Path(dirpath)
                    if reparse(dp):
                        continue
                    for fn in filenames:
                        fp = dp / fn
                        if _norm(fp) in protected_files or reparse(fp) or self._is_path_active(fp, lease_paths):
                            continue
                        try:
                            st = fp.stat()
                        except OSError:
                            continue
                        if st.st_mtime <= cutoff:
                            if not dry_run:
                                try:
                                    fp.unlink()
                                except OSError:
                                    continue
                            count += 1
                            freed += st.st_size
                    if not dry_run and dp != base:
                        with contextlib.suppress(OSError):
                            if not any(dp.iterdir()):
                                dp.rmdir()
        return {"count": count, "bytes": freed}

    def _gc_logs(self, now: float, days: int, lease_paths: list[Path], dry_run: bool) -> dict:
        logs_root = self.root / "logs"
        if not logs_root.is_dir() or days < 0:
            return {"count": 0, "bytes": 0}
        cutoff = now - days * 86400.0
        count = 0
        freed = 0
        for dirpath, _dirnames, filenames in os.walk(logs_root, topdown=False):
            dp = Path(dirpath)
            if reparse(dp):
                continue
            for fn in filenames:
                fp = dp / fn
                if reparse(fp) or self._is_path_active(fp, lease_paths):
                    continue
                try:
                    st = fp.stat()
                except OSError:
                    continue
                if st.st_mtime <= cutoff:
                    if not dry_run:
                        try:
                            fp.unlink()
                        except OSError:
                            continue
                    count += 1
                    freed += st.st_size
            if not dry_run and dp != logs_root:
                with contextlib.suppress(OSError):
                    if not any(dp.iterdir()):
                        dp.rmdir()
        return {"count": count, "bytes": freed}

    def _gc_worktrees(self, now: float, days: int, lease_paths: list[Path], gov_db: Path | None, dry_run: bool) -> dict:
        if days < 0:
            return {"count": 0, "bytes": 0}
        cutoff = now - days * 86400.0
        work_root = (self.root / "work").resolve()
        count = 0
        freed = 0
        active_wts: set[str] = set()
        candidates = []
        if gov_db and gov_db.is_file():
            try:
                c = sqlite3.connect(gov_db, timeout=10)
                c.row_factory = sqlite3.Row
                try:
                    has_tbl = c.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='liantiao_tasks'"
                    ).fetchone()
                    if has_tbl:
                        active_wts = {
                            _norm(r[0]) for r in c.execute(
                                "SELECT worktree FROM liantiao_tasks WHERE state IN ('running','queued') AND COALESCE(worktree,'')<>''"
                            )
                        }
                        candidates = c.execute(
                            "SELECT DISTINCT worktree, workdir, MAX(COALESCE(finished_at, created_at, 0)) AS last_ts "
                            "FROM liantiao_tasks WHERE state IN ('done','failed','interrupted','cancelled') "
                            "AND COALESCE(worktree,'')<>'' GROUP BY worktree"
                        ).fetchall()
                finally:
                    c.close()
            except sqlite3.Error:
                pass

        # Collect explicitly user-retained custom items under work/ (auto-discovered ones are GC-eligible)
        user_retained: set[str] = set()
        with self.connect() as c:
            for r in c.execute("SELECT path, purpose FROM items WHERE state='ready' AND retained=1"):
                purp = str(r["purpose"] or "")
                if not (purp.startswith("自动发现") or purp in ("work", "联调隔离代码", "MCP 会话任务工作目录")):
                    user_retained.add(_norm(r["path"]))

        handled: set[str] = set()
        cleaned_paths = []

        # 1) Tracked terminal liantiao worktrees (detach nested junctions safely!)
        for row in candidates:
            wt = Path(row["worktree"])
            if _norm(wt) in active_wts or _norm(wt) in handled:
                continue
            if not wt.exists():
                continue
            try:
                wt_res = wt.resolve() if not reparse(wt) else wt.absolute()
                if not wt_res.is_relative_to(work_root) or wt_res == work_root:
                    continue
            except OSError:
                continue
            if self._is_path_active(wt_res, lease_paths):
                continue
            last_ts = float(row["last_ts"] or 0)
            info = measure(wt_res)
            if max(last_ts, info["modified"]) > cutoff:
                continue
            handled.add(_norm(wt_res))
            if not dry_run:
                removed_ok = False
                workdir = Path(row["workdir"]) if row["workdir"] else None
                if workdir and workdir.is_dir() and not info["links"]:
                    with contextlib.suppress(Exception):
                        r = subprocess.run(
                            ["git", "-C", str(workdir), "worktree", "remove", "--force", str(wt_res)],
                            capture_output=True, timeout=20, creationflags=0x08000000 if os.name == "nt" else 0,
                        )
                        if r.returncode == 0 or not wt_res.exists():
                            removed_ok = True
                            subprocess.run(
                                ["git", "-C", str(workdir), "worktree", "prune"],
                                capture_output=True, timeout=15, creationflags=0x08000000 if os.name == "nt" else 0,
                            )
                if not removed_ok and wt_res.exists():
                    try:
                        _remove_tree_detach_junctions(wt_res, work_root)
                        removed_ok = not wt_res.exists()
                    except (OSError, ValueError):
                        continue
                if removed_ok:
                    cleaned_paths.append(str(wt_res))
            count += 1
            freed += info["bytes"]

        # 2) Expired orphaned worktrees / test dirs directly under ZERO-Data/work/ (excluding reserved dirs)
        if work_root.is_dir():
            for child in list(work_root.iterdir()):
                if child.name.casefold() in RESERVED_WORK_DIRS:
                    continue
                cn = _norm(child)
                if cn in handled or cn in active_wts or cn in user_retained:
                    continue
                if self._is_path_active(child, lease_paths):
                    continue
                if reparse(child):
                    try:
                        if os.lstat(child).st_mtime > cutoff:
                            continue
                    except OSError:
                        continue
                    if not dry_run:
                        with contextlib.suppress(OSError):
                            _detach_reparse(child)
                            cleaned_paths.append(str(child))
                    count += 1
                    continue
                if not child.is_dir():
                    continue
                info = measure(child)
                if info["modified"] > cutoff:
                    continue
                # Skip if any descendant is explicitly user-retained
                if any(Path(ur).is_relative_to(child) for ur in user_retained):
                    continue
                if not dry_run:
                    try:
                        _remove_tree_detach_junctions(child, work_root)
                        if not child.exists():
                            cleaned_paths.append(str(child))
                    except (OSError, ValueError):
                        continue
                count += 1
                freed += info["bytes"]

        if not dry_run and cleaned_paths:
            with self.connect() as c:
                for p in cleaned_paths:
                    c.execute("DELETE FROM items WHERE path=? OR path LIKE ?", (p, p + os.sep + "%"))
        return {"count": count, "bytes": freed}

    def _gc_output(self, now: float, days: int, keep_latest: int, lease_paths: list[Path], dry_run: bool) -> dict:
        """Clean expired items and excess older versioned archives in ZERO-Data/output/."""
        out_root = self.root / "output"
        if not out_root.is_dir() or reparse(out_root):
            return {"count": 0, "bytes": 0}
        cutoff = now - days * 86400.0 if days > 0 else 0.0
        keep_n = max(1, int(keep_latest))

        user_retained: set[str] = set()
        with self.connect() as c:
            for r in c.execute("SELECT path, purpose FROM items WHERE state='ready' AND retained=1"):
                purp = str(r["purpose"] or "")
                if not (purp.startswith("自动发现") or purp == "output"):
                    user_retained.add(_norm(r["path"]))

        count = 0
        freed = 0
        cleaned_paths: list[str] = []
        archive_groups: dict[str, list[tuple[float, str, Path, int]]] = {}

        for child in list(out_root.iterdir()):
            if child.name.casefold() == "visual":
                continue  # Handled by _gc_visual_captures
            if reparse(child) or self._is_path_active(child, lease_paths) or _norm(child) in user_retained:
                continue
            if child.is_file() and child.suffix.lower() in ARCHIVE_EXTS:
                try:
                    st = child.stat()
                except OSError:
                    continue
                key = _archive_series_key(child.name)
                archive_groups.setdefault(key, []).append((st.st_mtime, child.name, child, st.st_size))
            elif days > 0:
                info = measure(child)
                if info["links"] or info["modified"] > cutoff:
                    continue
                if not dry_run:
                    try:
                        _remove_path(child)
                        cleaned_paths.append(str(child))
                    except (OSError, ValueError):
                        continue
                count += 1
                freed += info["bytes"]

        # Prune older versioned archives beyond keep_latest per series
        for _key, entries in archive_groups.items():
            entries.sort(key=lambda x: (x[0], x[1]), reverse=True)
            for _mtime, _name, path, size in entries[keep_n:]:
                if not dry_run:
                    try:
                        _remove_path(path)
                        cleaned_paths.append(str(path))
                    except (OSError, ValueError):
                        continue
                count += 1
                freed += size

        if not dry_run and cleaned_paths:
            with self.connect() as c:
                for p in cleaned_paths:
                    c.execute("DELETE FROM items WHERE path=? OR path LIKE ?", (p, p + os.sep + "%"))
        return {"count": count, "bytes": freed}

    def _gc_recycle(self, now: float, days: int, dry_run: bool, include_all: bool = False) -> dict:
        if days < 0 and not include_all:
            return {"count": 0, "bytes": 0}
        cutoff = now - days * 86400.0
        recycle_root = (self.root / "recycle").resolve()
        count = 0
        freed = 0
        tracked_trash: set[str] = set()
        purged_ids = []

        with self.connect() as c:
            rows = c.execute("SELECT id, trash, updated FROM items WHERE state='recycled'").fetchall()
        for r in rows:
            trash = Path(r["trash"]) if r["trash"] else None
            if not trash:
                continue
            tracked_trash.add(_norm(trash))
            if not include_all and float(r["updated"] or 0) > cutoff:
                continue
            if trash.exists():
                try:
                    t_res = trash.resolve()
                    if not t_res.is_relative_to(recycle_root) or t_res == recycle_root:
                        continue
                except OSError:
                    continue
                if reparse(t_res):
                    continue
                info = measure(t_res)
                if info["links"]:
                    continue
                if not dry_run:
                    try:
                        _remove_path(t_res)
                    except OSError:
                        continue
                freed += info["bytes"]
                count += 1
                purged_ids.append((now, r["id"]))
            else:
                purged_ids.append((now, r["id"]))

        if not dry_run and purged_ids:
            with self.connect() as c:
                c.executemany("UPDATE items SET state='purged', trash='', updated=? WHERE id=?", purged_ids)

        # Orphaned folders in recycle/ not tracked in DB
        if recycle_root.is_dir():
            for child in list(recycle_root.iterdir()):
                if _norm(child) in tracked_trash or reparse(child):
                    continue
                info = measure(child)
                if info["links"]:
                    continue
                if include_all or info["modified"] <= cutoff:
                    if not dry_run:
                        try:
                            _remove_path(child)
                        except OSError:
                            continue
                    freed += info["bytes"]
                    count += 1

        return {"count": count, "bytes": freed}

    def _gc_memory_trash(self, now: float, days: int, mem_db: Path | None, dry_run: bool) -> dict:
        if not mem_db or not mem_db.is_file() or days < 0:
            return {"count": 0, "bytes": 0}
        cutoff = now - days * 86400.0
        try:
            c = sqlite3.connect(mem_db, timeout=10)
            c.row_factory = sqlite3.Row
            try:
                has_tbl = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone()
                if not has_tbl:
                    return {"count": 0, "bytes": 0}
                rows = c.execute(
                    "SELECT id FROM memories WHERE deleted_at > 0 AND deleted_at <= ? "
                    "AND COALESCE(pinned, 0) = 0 AND COALESCE(protected, 0) = 0",
                    (cutoff,),
                ).fetchall()
                ids = [int(r["id"]) for r in rows]
                if not dry_run and ids:
                    with c:
                        for mid in ids:
                            c.execute("DELETE FROM memories WHERE id=? AND deleted_at>0", (mid,))
                            c.execute("DELETE FROM memory_versions WHERE memory_id=?", (mid,))
                            c.execute(
                                "INSERT INTO memory_events(memory_id, event_type, actor_type, actor_display, detail, created_at) "
                                "VALUES(?, 'purge', 'system', '自动清理', '回收站超期自动永久删除（正文与版本已清除）', ?)",
                                (mid, now),
                            )
                return {"count": len(ids), "bytes": 0}
            finally:
                c.close()
        except sqlite3.Error:
            return {"count": 0, "bytes": 0}

    def _gc_catalog_hygiene(self, now: float, dry_run: bool) -> dict:
        """Remove dead/purged rows older than 7 days and cap events table at 5000 rows."""
        if dry_run:
            return {"count": 0, "bytes": 0}
        removed = 0
        with self.connect() as c:
            cur = c.execute("DELETE FROM items WHERE state='purged' AND updated < ?", (now - 7 * 86400.0,))
            removed += cur.rowcount or 0
            # Remove ready rows whose path no longer exists
            ready_rows = c.execute("SELECT id, path FROM items WHERE state='ready'").fetchall()
            dead = [(r["id"],) for r in ready_rows if not os.path.exists(r["path"])]
            if dead:
                c.executemany("DELETE FROM items WHERE id=?", dead)
                removed += len(dead)
            # Keep latest 5000 events
            c.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 5000)")
        return {"count": removed, "bytes": 0}

    def run_gc(
        self,
        dry_run: bool = False,
        policy_override: dict | None = None,
        governance_db: Path | str | None = None,
        memory_db: Path | str | None = None,
        include_all_recycle: bool = False,
    ) -> dict:
        t0 = time.time()
        policy = self.get_policy()
        if isinstance(policy_override, dict):
            policy.update(policy_override)
            policy = _normalize_policy(policy)

        gov_db = Path(governance_db) if governance_db else (self.root / "system" / "governance.db")
        mem_db = Path(memory_db) if memory_db else (self.root / "system" / "memory.db")
        lease_paths = self._active_lease_paths()

        breakdown = {
            "empty_sessions": self._gc_empty_sessions(t0, policy["empty_session_hours"], lease_paths, dry_run),
            "temp_cache": self._gc_transient_files(t0, policy["temp_days"], lease_paths, dry_run),
            "visual_captures": self._gc_visual_captures(t0, policy["captures_days"], policy["captures_max_mb"], lease_paths, gov_db, dry_run),
            "logs": self._gc_logs(t0, policy["logs_days"], lease_paths, dry_run),
            "worktrees": self._gc_worktrees(t0, policy["worktree_days"], lease_paths, gov_db, dry_run),
            "output": self._gc_output(t0, policy["output_days"], policy["output_keep_latest"], lease_paths, dry_run),
            "recycle": self._gc_recycle(t0, policy["recycle_days"], dry_run, include_all=include_all_recycle),
            "memory_trash": self._gc_memory_trash(t0, policy["memory_trash_days"], mem_db, dry_run),
            "catalog_hygiene": self._gc_catalog_hygiene(t0, dry_run),
        }
        total_count = sum(v["count"] for v in breakdown.values())
        total_bytes = sum(v["bytes"] for v in breakdown.values())
        elapsed_ms = int((time.time() - t0) * 1000)

        report = {
            "ok": True,
            "dry_run": bool(dry_run),
            "ts": t0,
            "elapsed_ms": elapsed_ms,
            "total_count": total_count,
            "total_bytes": total_bytes,
            "breakdown": breakdown,
            "policy": policy,
        }
        if not dry_run:
            self._save_last_gc(report)
            self.event("gc", "system", f"count={total_count} bytes={total_bytes} ms={elapsed_ms}")
        return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root")
    parser.add_argument("--action", default="list")
    args = parser.parse_args()
    request = json.loads(input() or "{}") if not os.sys.stdin.isatty() else {}
    try:
        storage = Storage(args.root)
        if args.action == "list":
            result = storage.scan(limit=int(request.get("limit", 500)))
        elif args.action == "retain":
            result = storage.retain(request["id"], bool(request["value"]))
        elif args.action == "batch_retain":
            result = storage.batch_retain(list(request.get("ids", [])), bool(request["value"]))
        elif args.action == "preview":
            result = storage.preview(request["id"], request.get("action", "recycle"))
        elif args.action == "change":
            result = storage.change(request["id"], request.get("action", "recycle"), request.get("confirmation", ""))
        elif args.action == "batch_preview":
            result = storage.batch_preview(list(request.get("ids", [])), request.get("action", "recycle"))
        elif args.action == "batch_change":
            result = storage.batch_change(list(request.get("entries", [])), request.get("action", "recycle"))
        elif args.action == "gc":
            result = storage.run_gc(
                dry_run=bool(request.get("dry_run", False)),
                policy_override=request.get("policy"),
                governance_db=request.get("governance_db"),
                memory_db=request.get("memory_db"),
                include_all_recycle=bool(request.get("include_all_recycle", False)),
            )
        elif args.action == "gc_policy_get":
            result = {"ok": True, "policy": storage.get_policy(), "last_run": storage.get_last_gc()}
        elif args.action == "gc_policy_set":
            result = storage.save_policy(request.get("policy") or request)
        elif args.action == "cleanup_session":
            result = storage.cleanup_session(request["scope"], dry_run=bool(request.get("dry_run", False)))
        else:
            raise ValueError("未知操作")
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        result = {"ok": False, "message": str(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
