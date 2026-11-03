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
