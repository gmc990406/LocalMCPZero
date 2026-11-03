"""Central ZERO-Data catalog and guarded, reversible maintenance. No model required."""
from __future__ import annotations
import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import time
import uuid
from pathlib import Path

CATEGORIES = ("system", "runtime", "tools", "work", "temp", "captures", "logs", "deliverables", "backups", "recycle")
PROTECTED = {"system", "runtime", "tools"}


def default_root():
    if os.environ.get("ZERO_DATA_ROOT"):
        return Path(os.environ["ZERO_DATA_ROOT"]).resolve()
    if os.environ.get("MCP_JOBDIR"):
        return Path(os.environ["MCP_JOBDIR"]).resolve().parent / "ZERO-Data"
    if os.environ.get("MCP_ZERO_EXE"):
        return Path(os.environ["MCP_ZERO_EXE"]).resolve().parent / "ZERO-Data"
    return Path(__file__).resolve().parent.parent


def alive(pid):
    if not pid: return False
    try:
        if os.name == "nt":
            import ctypes
            k=ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.restype=ctypes.c_void_p
            k.CloseHandle.argtypes=[ctypes.c_void_p]
            k.GetExitCodeProcess.argtypes=[ctypes.c_void_p,ctypes.POINTER(ctypes.c_ulong)]
            h=k.OpenProcess(0x1000,False,int(pid))
            if not h: return False
            code=ctypes.c_ulong()
            try: return bool(k.GetExitCodeProcess(h,ctypes.byref(code))) and code.value==259
            finally: k.CloseHandle(h)
        os.kill(int(pid),0)
        return True
    except (OSError,ValueError): return False


def reparse(path):
    s=path.lstat()
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s,"st_file_attributes",0) & 0x400)


def measure(path):
    count=size=0
    newest=0.0
    links=False
    stack=[path]
    while stack:
        p=stack.pop()
        try:
            s=p.lstat();newest=max(newest,s.st_mtime)
            if reparse(p): links=True;continue
            if p.is_dir(): stack.extend(p.iterdir())
            elif p.is_file(): count+=1;size+=s.st_size
        except OSError: continue
    return {"bytes":size,"files":count,"modified":newest,"links":links}


class Storage:
    def __init__(self,root=None):
        self.root=Path(root or default_root()).resolve()
        self._scopes=set()
        for name in CATEGORIES: (self.root/name).mkdir(parents=True,exist_ok=True)
        self.db=self.root/"system/storage.db"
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
        c=sqlite3.connect(self.db,timeout=15);c.row_factory=sqlite3.Row
        try:
            with c: yield c
        finally: c.close()

    def event(self,action,item,detail=""):
        with self.connect() as c: c.execute("INSERT INTO events(ts,action,item,detail) VALUES(?,?,?,?)",(time.time(),action,item,detail))

    def category(self,path):
        p=Path(path).absolute()
        try: parts=p.relative_to(self.root).parts
        except ValueError: return "external"
        return parts[0] if parts else "root"

    def checked(self,path):
        p=Path(path).absolute()
        if not p.is_relative_to(self.root) or p==self.root: raise ValueError("路径不在受管理的数据目录内")
        for part in (p,*p.parents):
            if part==self.root: break
            if part.exists() and reparse(part): raise ValueError("不允许清理符号链接或目录联接")
        if not p.resolve().is_relative_to(self.root): raise ValueError("路径越界")
        return p

    def register(self,path,kind="artifact",owner="",task="",purpose="",retain=True):
        p=Path(path).absolute()
        category=self.category(p)
        if category in PROTECTED or category in ("external","root","recycle"): retain=True
        item=uuid.uuid4().hex[:20]
        with self.connect() as c:
            c.execute("INSERT INTO items(id,path,kind,owner,task,purpose,retained,updated) VALUES(?,?,?,?,?,?,?,?) "
                      "ON CONFLICT(path) WHERE state='ready' DO UPDATE SET purpose=CASE WHEN excluded.purpose<>'' THEN excluded.purpose ELSE items.purpose END,"
                      "owner=CASE WHEN excluded.owner<>'' THEN excluded.owner ELSE items.owner END,"
                      "task=CASE WHEN excluded.task<>'' THEN excluded.task ELSE items.task END,updated=excluded.updated",
                      (item,str(p),kind,owner[:100],task[:100],purpose[:500],int(retain),time.time()))
            item=c.execute("SELECT id FROM items WHERE path=? AND state='ready'",(str(p),)).fetchone()[0]
        return item

    def retain(self,item,value):
        row=self.get(item)
        if not value and self.category(row["path"]) in PROTECTED|{"external","root","recycle"}:
            raise ValueError("系统数据、依赖及外部项目受保护")
        with self.connect() as c: c.execute("UPDATE items SET retained=?,updated=? WHERE id=?",(int(value),time.time(),item))
        self.event("retain",item,str(bool(value)))
        return {"ok":True,"id":item,"retained":bool(value)}

    def get(self,item):
        with self.connect() as c: row=c.execute("SELECT * FROM items WHERE id=?",(item,)).fetchone()
        if not row: raise ValueError("找不到登记的产物")
        return dict(row)

    def lease(self,path,pid):
        key=uuid.uuid4().hex
        with self.connect() as c: c.execute("INSERT INTO leases VALUES(?,?,?,?)",(key,str(Path(path).absolute()),int(pid),time.time()))
        return key

    def release(self,key):
        with self.connect() as c: c.execute("DELETE FROM leases WHERE id=?",(key,))

    def active(self,path):
        p=Path(path).absolute()
        # The desktop log is opened repeatedly by ZERO; a short gap between writes
        # is not permission to move it. Protect it for the lifetime of the host.
        host = os.environ.get("ZERO_HOST_PID") or os.environ.get("MCP_HOST_PID")
        if host and alive(host) and p == self.root / "logs" / "ZERO.log":
            return True
        with self.connect() as c: rows=c.execute("SELECT * FROM leases").fetchall()
        active=False
        for row in rows:
            if not alive(row["pid"]): self.release(row["id"]);continue
            q=Path(row["path"])
            if q==p or q.is_relative_to(p) or p.is_relative_to(q): active=True
        return active

    def scope(self,owner,task="adhoc",label=""):
        key=hashlib.sha256(str(owner or "unidentified").encode()).hexdigest()[:12]
        safe_task="".join(x for x in str(task)[:80] if x.isalnum() or x in "-_") or "adhoc"
        p=self.root/"work/sessions"/key/safe_task
        for name in ("scripts","temp","downloads","output","build","cache"): (p/name).mkdir(parents=True,exist_ok=True)
        if str(p) not in self._scopes:
            self.register(p,"task",owner=label or key,task=safe_task,purpose="MCP 会话任务工作目录",retain=True)
            for name in ("scripts","temp","downloads","output","build","cache"):
                self.register(p/name,name,owner=label or key,task=safe_task,purpose="任务 "+name,retain=name not in {"temp","cache","build"})
            self._scopes.add(str(p))
        return p

    def environment(self,scope):
        p=self.checked(scope);env=os.environ.copy()
        env.update(ZERO_DATA_ROOT=str(self.root),ZERO_TASK_DIR=str(p),ZERO_OUTPUT_DIR=str(p/"output"),
                   TEMP=str(p/"temp"),TMP=str(p/"temp"),TMPDIR=str(p/"temp"),
                   PYTHONPYCACHEPREFIX=str(p/"cache/python"),XDG_CACHE_HOME=str(p/"cache"),
                   PIP_CACHE_DIR=str(self.root/"tools/cache/pip"),DOTNET_CLI_HOME=str(self.root/"tools/cache/dotnet"))
        env["ZERO_TEST_ARTIFACTS"]=str(p/"output/test-evidence")
        env["ZVFIX_ENV_ROOT"]=str(p/"temp/isolated-tests")
        env["ZERO_BUILD_ROOT"]=str(p/"build")
        env["NPM_CONFIG_CACHE"]=str(self.root/"tools/cache/npm")
        env["YARN_CACHE_FOLDER"]=str(self.root/"tools/cache/yarn")
        env["UV_CACHE_DIR"]=str(self.root/"tools/cache/uv")
        # Default destinations for common tools; do not rewrite HOME/USERPROFILE
        # because external agent credentials and user project settings live there.
        env["ZERO_SCRIPT_DIR"]=str(p/"scripts")
        env["ZERO_DOWNLOAD_DIR"]=str(p/"downloads")
        env["ZERO_BUILD_DIR"]=str(p/"build")
        env["ZERO_CAPTURE_DIR"]=str(self.root/"captures")
        env["NUGET_PACKAGES"]=str(self.root/"tools/cache/nuget/packages")
        env["GRADLE_USER_HOME"]=str(self.root/"tools/cache/gradle")
        env["GOCACHE"]=str(self.root/"tools/cache/go/build")
        env["GOMODCACHE"]=str(self.root/"tools/cache/go/mod")
        env["COMPOSER_CACHE_DIR"]=str(self.root/"tools/cache/composer")
        env["PLAYWRIGHT_BROWSERS_PATH"]=str(self.root/"tools/cache/playwright")
        env["PUPPETEER_CACHE_DIR"]=str(self.root/"tools/cache/puppeteer")
        return env

    def discover_task_outputs(self, limit=600):
        """Bounded discovery for outputs created by subprocesses, not only MCP write_file.
        Enumerate direct scope children and grouped output folders; never traverse
        huge node_modules/obj trees or follow a junction outside ZERO-Data."""
        scopes=self.root/"work"/"sessions"
        if not scopes.is_dir(): return 0
        with self.connect() as c:
            known={r[0] for r in c.execute("SELECT path FROM items WHERE state='ready'")}
        added=0
        transient={"temp","cache","build"}
        def record(path, bucket, owner, task):
            nonlocal added
            if added>=limit or str(path) in known: return
            try:
                if reparse(path): return
            except OSError: return
            self.register(path, bucket, owner=owner, task=task,
                          purpose="MCP 自动发现 · "+("可重建的中间产物" if bucket in transient else "未分类成果；需人工确认"),
                          retain=bucket not in transient)
            known.add(str(path));added+=1
        for owner_dir in scopes.iterdir():
            if added>=limit: break
            if not owner_dir.is_dir() or reparse(owner_dir): continue
            for task_dir in owner_dir.iterdir():
                if added>=limit: break
                if not task_dir.is_dir() or reparse(task_dir): continue
                record(task_dir,"task",owner_dir.name,task_dir.name)
                for bucket in task_dir.iterdir():
                    if added>=limit: break
                    if reparse(bucket): continue
                    classification=bucket.name if bucket.name in {"temp","cache","build","scripts","downloads","output"} else "artifact"
                    if classification=="artifact":
                        record(bucket,classification,owner_dir.name,task_dir.name)
                        continue
                    record(bucket,classification,owner_dir.name,task_dir.name)
                    if bucket.is_dir():
                        for child in bucket.iterdir():
                            if added>=limit: break
                            if reparse(child): continue
                            record(child,classification,owner_dir.name,task_dir.name)
        return added

    def scan(self):
        # Discover visible children; unknown data is retained until explicitly classified.
        for category in CATEGORIES:
            if category=="recycle": continue
            for p in (self.root/category).iterdir():
                if p.is_symlink(): continue
                self.register(p,category,purpose="自动发现；待归类" if category=="work" else category,
                              retain=category not in {"temp","captures","logs"})
        self.discover_task_outputs()
        with self.connect() as c: rows=[dict(r) for r in c.execute("SELECT * FROM items ORDER BY updated DESC LIMIT 1000")]
        result=[]
        for row in rows:
            source=Path(row["trash"])/"payload" if row["state"]=="recycled" else Path(row["path"])
            if not source.exists(): continue
            row.update(measure(source));row["category"]=self.category(row["path"])
            row["active"]=self.active(row["path"])
            row["display_path"]=str(Path(row["path"]).relative_to(self.root)) if row["category"]!="external" else row["path"]
            row["can_clean"]=not row["retained"] and not row["active"] and not row["links"] and row["category"] not in PROTECTED|{"external","root","recycle"}
            result.append(row)
        # Totals count categories once, not overlapping catalog entries.
        totals={name:measure(self.root/name)["bytes"] for name in CATEGORIES}
        return {"ok":True,"root":str(self.root),"categories":totals,"bytes":sum(totals.values()),"items":result}

    def preview(self,item,action="recycle"):
        row=self.get(item)
        if action not in ("recycle","restore","purge"): raise ValueError("未知操作")
        p=self.checked(row["path"])
        if action=="recycle":
            if row["state"]!="ready" or row["retained"] or self.category(p) in PROTECTED|{"external","root","recycle"}: raise ValueError("产物已保留或属于保护目录")
            if self.active(p): raise ValueError("仍有任务或进程使用该产物")
            # A parent cannot bypass a child's retained/active policy.
            with self.connect() as c: children=c.execute("SELECT * FROM items WHERE state='ready'").fetchall()
            for child in children:
                q=Path(child["path"])
                if q!=p and q.is_relative_to(p) and (child["retained"] or self.active(q)):
                    raise ValueError("目录中包含已保留或运行中的子项")
            source=p
        else:
            if row["state"]!="recycled": raise ValueError("该产物不在回收区")
            trash=self.checked(row["trash"])
            if not trash.is_relative_to(self.root/"recycle"): raise ValueError("回收路径异常")
            source=trash/"payload"
            if action=="restore" and p.exists(): raise ValueError("原位置已有文件，未覆盖")
            if self.active(p): raise ValueError("任务仍在使用原位置")
        if not source.exists(): raise ValueError("文件不存在")
        info=measure(source)
        if info["links"]: raise ValueError("包含目录联接，未执行清理")
        token=hashlib.sha256(json.dumps([item,action,row,info],sort_keys=True).encode()).hexdigest()
        return {"ok":True,"id":item,"action":action,"path":str(p),**info,"confirmation":token,"preview":True}

    def change(self,item,action="recycle",confirmation=""):
        preview=self.preview(item,action)
        if not confirmation or confirmation!=preview["confirmation"]: raise ValueError("请先预览；目录变化后需要重新预览")
        row=self.get(item);p=Path(row["path"])
        if action=="recycle":
            trash=self.root/"recycle"/(item+"-"+uuid.uuid4().hex[:8]);trash.mkdir()
            try: os.replace(p,trash/"payload")
            except OSError:
                trash.rmdir();raise ValueError("文件被占用或无法移动，未清理")
            state="recycled"
        elif action=="restore":
            trash=Path(row["trash"]);p.parent.mkdir(parents=True,exist_ok=True)
            os.replace(trash/"payload",p);trash.rmdir();state="ready"
        else:
            trash=Path(row["trash"]);payload=trash/"payload"
            shutil.rmtree(payload) if payload.is_dir() else payload.unlink()
            trash.rmdir();state="purged"
        with self.connect() as c:
            c.execute("UPDATE items SET state=?,trash=?,updated=? WHERE id=?",(state,str(trash) if state=="recycled" else "",time.time(),item))
        self.event(action,item,preview["confirmation"])
        return {"ok":True,"id":item,"state":state,"bytes":preview["bytes"]}


def main():
    parser=argparse.ArgumentParser();parser.add_argument("--root");parser.add_argument("--action",default="list")
    args=parser.parse_args();request=json.loads(input() or "{}") if not os.sys.stdin.isatty() else {}
    try:
        storage=Storage(args.root)
        if args.action=="list": result=storage.scan()
        elif args.action=="retain": result=storage.retain(request["id"],bool(request["value"]))
        elif args.action=="preview": result=storage.preview(request["id"],request.get("action","recycle"))
        elif args.action=="change": result=storage.change(request["id"],request.get("action","recycle"),request.get("confirmation",""))
        else: raise ValueError("未知操作")
    except (OSError,ValueError,KeyError,sqlite3.Error) as exc: result={"ok":False,"message":str(exc)}
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__=="__main__": raise SystemExit(main())
