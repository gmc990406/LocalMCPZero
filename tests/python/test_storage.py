"""Storage behavior, filesystem boundaries and a real isolated MCP round trip."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"src/ZERO/Resources"))
from zero_storage import Storage, PROTECTED


@pytest.fixture
def store(tmp_path): return Storage(tmp_path/"ZERO-Data")


def artifact(store,relative="temp/task/result.txt",retain=False):
    p=store.root/relative;p.parent.mkdir(parents=True,exist_ok=True);p.write_text("valuable test input",encoding="utf-8")
    return p,store.register(p,purpose="isolated test",retain=retain)


def test_recycle_restore_and_purge_are_distinct(store):
    p,item=artifact(store)
    with pytest.raises(ValueError,match="预览"): store.change(item)
    preview=store.preview(item)
    assert store.change(item,confirmation=preview["confirmation"])["state"]=="recycled"
    assert not p.exists()
    reopened=Storage(store.root)
    preview=reopened.preview(item,"restore")
    reopened.change(item,"restore",preview["confirmation"])
    assert p.read_text()=="valuable test input"
    preview=reopened.preview(item);reopened.change(item,confirmation=preview["confirmation"])
    preview=reopened.preview(item,"purge");reopened.change(item,"purge",preview["confirmation"])
    assert not p.exists() and reopened.get(item)["state"]=="purged"


def test_changed_file_invalidates_cleanup_preview(store):
    p,item=artifact(store);preview=store.preview(item)
    p.write_text("changed after preview with more bytes")
    with pytest.raises(ValueError,match="重新预览"): store.change(item,confirmation=preview["confirmation"])
    assert p.exists()


@pytest.mark.parametrize("category",sorted(PROTECTED))
def test_private_system_and_runtime_cannot_be_released(store,category):
    p,item=artifact(store,category+"/protected.txt")
    with pytest.raises(ValueError,match="保护"): store.retain(item,False)
    with pytest.raises(ValueError): store.preview(item)
    assert p.exists()


def test_formal_deliverable_defaults_to_retained(store):
    p,item=artifact(store,"deliverables/report.md",True)
    with pytest.raises(ValueError): store.preview(item)
    store.retain(item,False)
    assert store.preview(item)["files"]==1


def test_external_business_project_is_never_deleted(store,tmp_path):
    p=tmp_path/"business.cs";p.write_text("user code")
    item=store.register(p,retain=False)
    assert store.get(item)["retained"]==1
    with pytest.raises(ValueError): store.retain(item,False)
    with pytest.raises(ValueError): store.preview(item)
    assert p.read_text()=="user code"


def test_live_process_lease_protects_directory_and_descendants(store):
    p,item=artifact(store)
    lease=store.lease(p.parent,os.getpid())
    with pytest.raises(ValueError,match="进程"): store.preview(item)
    store.release(lease)
    assert store.preview(item)["id"]==item


def test_parent_cannot_bypass_retained_child(store):
    p,child=artifact(store,retain=True)
    parent=store.register(p.parent,retain=False)
    with pytest.raises(ValueError,match="子项"): store.preview(parent)
    store.retain(child,False)
    assert store.preview(parent)["files"]==1


def test_recreated_path_has_separate_recycle_identity(store):
    p,old=artifact(store);preview=store.preview(old);store.change(old,confirmation=preview["confirmation"])
    p.write_text("new generation")
    new=store.register(p,retain=False)
    assert new!=old
    with pytest.raises(ValueError,match="已有文件"): store.preview(old,"restore")
    rows=store.scan()["items"]
    assert len([r for r in rows if r["state"]=="recycled"])==1
    assert any(r["id"]==new and r["state"]=="ready" for r in rows)


def test_symlink_or_junction_cannot_redirect_cleanup(store,tmp_path):
    outside=tmp_path/"outside";outside.mkdir();(outside/"keep.txt").write_text("keep")
    linked=store.root/"temp/link"
    try: linked.symlink_to(outside,target_is_directory=True)
    except OSError: pytest.skip("Windows symlink privilege unavailable")
    item=store.register(linked,retain=False)
    with pytest.raises(ValueError): store.preview(item)
    parent=store.register(linked.parent,retain=False)
    with pytest.raises(ValueError): store.preview(parent)
    assert (outside/"keep.txt").exists()


def test_scope_and_child_environment_are_managed_without_changing_home(store):
    before=dict(os.environ)
    p=store.scope("web-client-A","task-123","ChatGPT")
    q=store.scope("web-client-B","task-123","Grok")
    assert p!=q and p.is_relative_to(store.root)
    env=store.environment(p)
    for key in ("TEMP","TMP","TMPDIR","ZERO_OUTPUT_DIR","PIP_CACHE_DIR","ZERO_BUILD_ROOT","NPM_CONFIG_CACHE"):
        assert Path(env[key]).is_relative_to(store.root)
    assert os.environ==before
    rows=store.scan()["items"]
    assert any(r["owner"]=="ChatGPT" and r["task"]=="task-123" for r in rows)


def test_real_mcp_default_paths_environment_and_recycle(tmp_path):
    import zvfix_env as Z
    root=tmp_path/"managed"
    inst=Z.Isolated("storage_e2e",copy_live=False,extra_env={"ZERO_DATA_ROOT":str(root),"MCP_CAPTUREDIR":str(root/"captures")}).start()
    async def drive():
        from mcp import ClientSession,types
        from mcp.client.streamable_http import streamablehttp_client
        headers=inst.headers({"x-zero-conversation-id":"storage-e2e"})
        async with streamablehttp_client(inst.url,headers=headers,timeout=30) as streams:
            async with ClientSession(streams[0],streams[1],client_info=types.Implementation(name="storage-test",version="1")) as session:
                await session.initialize()
                async def call(name,args):
                    result=await session.call_tool(name,args)
                    assert not result.isError, name
                    text="".join(c.text for c in result.content if hasattr(c,"text"))
                    return text
                def body(text): return json.JSONDecoder().raw_decode(text.lstrip())[0]
                await call("write_file",{"path":"sample.txt","content":"managed output"})
                found=list((root/"work/sessions").rglob("sample.txt"));assert len(found)==1
                command='python -c "import os,json; print(json.dumps(dict(cwd=os.getcwd(),temp=os.environ[\'TEMP\'],out=os.environ[\'ZERO_OUTPUT_DIR\'])))"'
                text=await call("run_command",{"command":command})
                line=next(line for line in text.splitlines() if line.startswith("{"))
                env=json.loads(line)
                assert all(Path(v).is_relative_to(root) for v in env.values())
                entry=body(await call("data_register",{"path":str(found[0]),"purpose":"临时验证","retain":False}))
                preview=body(await call("data_maintain",{"item_id":entry["id"]}))
                await call("data_maintain",{"item_id":entry["id"],"preview":False,"confirmation":preview["confirmation"]})
                assert not found[0].exists()
                preview=body(await call("data_maintain",{"item_id":entry["id"],"action":"restore"}))
                await call("data_maintain",{"item_id":entry["id"],"action":"restore","preview":False,"confirmation":preview["confirmation"]})
                assert found[0].read_text()=="managed output"
    try: asyncio.run(drive())
    finally: inst.stop()


def test_managed_git_work_does_not_inherit_program_repository(tmp_path):
    import zero_task_runtime as TR
    outer=tmp_path/"program-repository";outer.mkdir()
    (outer/"application.cs").write_text("application source")
    exe,repo,head,_=TR.prepare_snapshot(outer,"OUTER")
    inner=outer/"ZERO-Data/work/T-9";inner.mkdir(parents=True)
    (inner/"input.txt").write_text("task input")
    _,taskrepo,commit,_=TR.prepare_snapshot(inner,"INNER")
    assert taskrepo==inner.resolve() and (inner/".git").is_dir()
    assert TR.git(exe,taskrepo,["show",commit+":input.txt"]).stdout==b"task input"
    assert TR.git(exe,repo,["rev-parse","HEAD"]).stdout.decode().strip()==head


def _age(path: Path, days: float):
    ts = os.path.getmtime(path) - days * 86400.0
    os.utime(path, (ts, ts))
    if path.is_dir():
        for p in path.rglob("*"):
            os.utime(p, (ts, ts))


def test_policy_persistence_and_bounds(store):
    pol = store.get_policy()
    assert pol["enabled"] is True
    assert pol["temp_days"] == 3
    res = store.save_policy({"enabled": False, "temp_days": 9999, "interval_minutes": 1})
    assert res["ok"] is True
    reloaded = Storage(store.root).get_policy()
    assert reloaded["enabled"] is False
    assert reloaded["temp_days"] == 365
    assert reloaded["interval_minutes"] == 5


def test_gc_empty_sessions_temp_logs_and_recycle(store):
    import time as _t
    # 1. Expired empty session vs non-empty session
    old_empty = store.scope("owner-old", "empty-task", "OldClient")
    _age(old_empty, 5)
    keep_sess = store.scope("owner-keep", "active-task", "KeepClient")
    (keep_sess / "output" / "deliverable.txt").write_text("keep me", encoding="utf-8")
    _age(keep_sess, 5)

    # 2. Expired temp & session build vs fresh temp
    old_tmp = store.root / "temp" / "old.tmp"
    old_tmp.write_text("garbage", encoding="utf-8")
    _age(old_tmp, 10)
    fresh_tmp = store.root / "temp" / "fresh.tmp"
    fresh_tmp.write_text("keep", encoding="utf-8")

    # 3. Expired log vs leased active log
    old_log = store.root / "logs" / "old.log"
    old_log.write_text("old log", encoding="utf-8")
    _age(old_log, 10)
    active_log = store.root / "logs" / "live.log"
    active_log.write_text("live log", encoding="utf-8")
    _age(active_log, 10)
    lease = store.lease(active_log, os.getpid())

    # 4. Expired recycle item vs fresh recycle item
    p_old_rec, id_old_rec = artifact(store, "temp/rec_old.txt", retain=False)
    pv = store.preview(id_old_rec)
    store.change(id_old_rec, confirmation=pv["confirmation"])
    with store.connect() as c:
        c.execute("UPDATE items SET updated=? WHERE id=?", (_t.time() - 15 * 86400.0, id_old_rec))
    p_new_rec, id_new_rec = artifact(store, "temp/rec_new.txt", retain=False)
    pv2 = store.preview(id_new_rec)
    store.change(id_new_rec, confirmation=pv2["confirmation"])

    # Dry run first must not delete anything
    dry = store.run_gc(dry_run=True)
    assert dry["dry_run"] is True
    assert dry["breakdown"]["empty_sessions"]["count"] == 1
    assert dry["breakdown"]["temp_cache"]["count"] >= 1
    assert dry["breakdown"]["logs"]["count"] == 1
    assert dry["breakdown"]["recycle"]["count"] == 1
    assert old_empty.exists() and old_tmp.exists() and old_log.exists()

    # Execute GC
    rep = store.run_gc(dry_run=False)
    store.release(lease)
    assert rep["ok"] is True
    assert not old_empty.exists()
    assert keep_sess.exists() and (keep_sess / "output" / "deliverable.txt").exists()
    assert not old_tmp.exists() and fresh_tmp.exists()
    assert not old_log.exists() and active_log.exists()
    assert store.get(id_old_rec)["state"] == "purged"
    assert store.get(id_new_rec)["state"] == "recycled"
    assert store.get_last_gc() is not None


def test_gc_visual_captures_worktrees_and_memory_trash(store, tmp_path):
    import sqlite3, time as _t
    now = _t.time()

    # Setup governance.db with visual_sessions/visual_observations and liantiao_tasks
    gov_db = store.root / "system" / "governance.db"
    cap_ui = store.root / "captures" / "ui"
    cap_ui.mkdir(parents=True, exist_ok=True)
    old_shot = cap_ui / "old.png"; old_shot.write_bytes(b"12345")
    wait_shot = cap_ui / "wait.png"; wait_shot.write_bytes(b"67890")
    wt_done = store.root / "work" / "wt_done"; wt_done.mkdir(parents=True); (wt_done / "a.txt").write_text("x")
    _age(wt_done, 15)
    wt_run = store.root / "work" / "wt_run"; wt_run.mkdir(parents=True); (wt_run / "b.txt").write_text("y")
    _age(wt_run, 15)

    c = sqlite3.connect(gov_db)
    c.executescript("""
        CREATE TABLE visual_sessions(id TEXT PRIMARY KEY, state TEXT);
        CREATE TABLE visual_observations(id TEXT PRIMARY KEY, session_id TEXT, ts REAL, capture_file TEXT, bytes INTEGER, pruned_at REAL);
        CREATE TABLE liantiao_tasks(id TEXT PRIMARY KEY, state TEXT, worktree TEXT, workdir TEXT, created_at REAL, finished_at REAL);
    """)
    c.execute("INSERT INTO visual_sessions VALUES('s1','completed'),('s2','waiting_user')")
    c.execute("INSERT INTO visual_observations VALUES('o1','s1',?,?,5,0)", (now - 15 * 86400, "old.png"))
    c.execute("INSERT INTO visual_observations VALUES('o2','s2',?,?,5,0)", (now - 15 * 86400, "wait.png"))
    c.execute("INSERT INTO liantiao_tasks VALUES('t1','done',?,'',?,?)", (str(wt_done), now - 15 * 86400, now - 15 * 86400))
    c.execute("INSERT INTO liantiao_tasks VALUES('t2','running',?,'',?,0)", (str(wt_run), now - 15 * 86400))
    c.commit(); c.close()

    # Setup memory.db with expired trash, pinned trash, and fresh trash
    mem_db = store.root / "system" / "memory.db"
    mc = sqlite3.connect(mem_db)
    mc.executescript("""
        CREATE TABLE memories(id INTEGER PRIMARY KEY, content TEXT, deleted_at REAL DEFAULT 0, pinned INTEGER DEFAULT 0, protected INTEGER DEFAULT 0);
        CREATE TABLE memory_versions(memory_id INTEGER, revision INTEGER);
        CREATE TABLE memory_events(memory_id INTEGER, event_type TEXT, actor_type TEXT, actor_display TEXT, detail TEXT, created_at REAL);
    """)
    mc.execute("INSERT INTO memories VALUES(1,'expired',?,0,0)", (now - 20 * 86400,))
    mc.execute("INSERT INTO memories VALUES(2,'pinned',?,1,0)", (now - 20 * 86400,))
    mc.execute("INSERT INTO memories VALUES(3,'fresh',?,0,0)", (now - 2 * 86400,))
    mc.execute("INSERT INTO memory_versions VALUES(1,1),(2,1),(3,1)")
    mc.commit(); mc.close()

    rep = store.run_gc(dry_run=False, governance_db=gov_db, memory_db=mem_db)
    assert rep["breakdown"]["visual_captures"]["count"] == 1
    assert not old_shot.exists() and wait_shot.exists()
    assert rep["breakdown"]["worktrees"]["count"] == 1
    assert not wt_done.exists() and wt_run.exists()
    assert rep["breakdown"]["memory_trash"]["count"] == 1

    mc = sqlite3.connect(mem_db)
    remaining = [r[0] for r in mc.execute("SELECT id FROM memories ORDER BY id").fetchall()]
    events = mc.execute("SELECT memory_id, event_type FROM memory_events").fetchall()
    mc.close()
    assert remaining == [2, 3]
    assert (1, "purge") in events


def test_batch_operations_and_session_cleanup_and_opt_protection(store):
    p1, id1 = artifact(store, "temp/b1.txt", retain=True)
    p2, id2 = artifact(store, "temp/b2.txt", retain=True)
    br = store.batch_retain([id1, id2], False)
    assert br["success"] == 2
    bp = store.batch_preview([id1, id2], "recycle")
    assert bp["count"] == 2
    entries = [{"id": x["id"], "confirmation": x["confirmation"]} for x in bp["approved"]]
    bc = store.batch_change(entries, "recycle")
    assert bc["completed"] == 2 and not p1.exists() and not p2.exists()

    # cleanup_session removes temp/cache/build only
    sc = store.scope("batch-owner", "t1", "BatchClient")
    (sc / "temp" / "junk.txt").write_text("junk")
    (sc / "output" / "keep.txt").write_text("keep")
    cl = store.cleanup_session(sc, dry_run=False)
    assert cl["count"] == 1
    assert not (sc / "temp" / "junk.txt").exists()
    assert (sc / "output" / "keep.txt").exists()

    # liantiao/opt is protected
    opt = store.root / "liantiao" / "opt" / "enforcement.json"
    opt.parent.mkdir(parents=True, exist_ok=True); opt.write_text("{}")
    oid = store.register(opt, retain=False)
    assert store.get(oid)["retained"] == 1
    with pytest.raises(ValueError, match="保护"):
        store.retain(oid, False)


def test_gc_detaches_junctions_safely_and_prunes_output_archives(store, tmp_path):
    # 1. Expired work dir containing a junction/symlink to an external folder
    outside = tmp_path / "external_third_party"
    outside.mkdir()
    keep_file = outside / "precious.dll"
    keep_file.write_text("do not delete", encoding="utf-8")

    stale_wt = store.root / "work" / "b09_stale_test"
    stale_wt.mkdir(parents=True)
    (stale_wt / "temp.txt").write_text("old", encoding="utf-8")
    link = stale_wt / "third_party"
    junction_created = False
    try:
        link.symlink_to(outside, target_is_directory=True)
        junction_created = True
    except OSError:
        if os.name == "nt":
            import subprocess
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
            junction_created = r.returncode == 0
    _age(stale_wt, 20)

    # 2. Versioned release zips in output/ (keep latest 2 per series)
    out = store.root / "output"
    out.mkdir(parents=True, exist_ok=True)
    for idx, ver in enumerate(["v2.0.0-20261104", "v3.0.0-20261105", "v3.6.1-20261106", "v3.6.2-20261106"]):
        f = out / f"GeoWorkspaceStudio-{ver}.zip"
        f.write_bytes(b"Z" * 1024)
        ts = os.path.getmtime(f) - (30 - idx) * 86400.0
        os.utime(f, (ts, ts))
    solo = out / "ZEROGIS_V2_Full_20261109.zip"
    solo.write_bytes(b"S" * 512)
    _age(solo, 25)
    old_doc = out / "old_note.md"
    old_doc.write_text("old note", encoding="utf-8")
    _age(old_doc, 25)

    rep = store.run_gc(dry_run=False)
    assert rep["ok"] is True
    # Stale worktree removed, external target 100% untouched!
    assert not stale_wt.exists()
    if junction_created:
        assert keep_file.exists() and keep_file.read_text(encoding="utf-8") == "do not delete"
    # Output archives: latest 2 kept, older 2 pruned, solo series kept, old non-archive pruned
    assert (out / "GeoWorkspaceStudio-v3.6.2-20261106.zip").exists()
    assert (out / "GeoWorkspaceStudio-v3.6.1-20261106.zip").exists()
    assert not (out / "GeoWorkspaceStudio-v3.0.0-20261105.zip").exists()
    assert not (out / "GeoWorkspaceStudio-v2.0.0-20261104.zip").exists()
    assert solo.exists()
    assert not old_doc.exists()
