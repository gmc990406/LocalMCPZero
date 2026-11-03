"""Every ZERO MCP path—liaison or not—uses centrally managed artifact folders."""
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/ZERO/Resources"))
from zero_storage import Storage


def test_generated_subprocess_files_appear_in_data_catalog(tmp_path):
    store = Storage(tmp_path / "ZERO-Data")
    scope = store.scope("chat-17", "adhoc", "ChatGPT")
    unregistered_cache = scope / "cache" / "intermediate.bin"
    unregistered_cache.write_bytes(b"cache")
    unregistered_output = scope / "output" / "result.md"
    unregistered_output.write_text("important report", encoding="utf-8")
    unknown_dir = scope / "custom_folder"
    unknown_dir.mkdir()
    scanned = store.scan()
    found = {x["path"]: x for x in scanned["items"]}
    assert str(unregistered_cache) in found
    assert found[str(unregistered_cache)]["retained"] == 0
    assert found[str(unregistered_cache)]["can_clean"]
    assert str(unregistered_output) in found
    assert found[str(unregistered_output)]["retained"] == 1
    assert str(unknown_dir) in found
    assert found[str(unknown_dir)]["retained"] == 1


def test_every_tool_environment_location_is_central(tmp_path):
    store = Storage(tmp_path / "ZERO-Data")
    task = store.scope("browser-client-21", "adhoc")
    env = store.environment(task)
    keys = ("ZERO_DATA_ROOT", "ZERO_TASK_DIR", "ZERO_OUTPUT_DIR", "ZERO_SCRIPT_DIR",
            "ZERO_DOWNLOAD_DIR", "ZERO_BUILD_DIR", "TEMP", "TMP", "TMPDIR",
            "PYTHONPYCACHEPREFIX", "NUGET_PACKAGES", "GRADLE_USER_HOME",
            "GOCACHE", "GOMODCACHE", "COMPOSER_CACHE_DIR",
            "PLAYWRIGHT_BROWSERS_PATH", "PUPPETEER_CACHE_DIR")
    assert all(Path(env[k]).is_relative_to(store.root) for k in keys)
    # External OS user profile and agent credentials must not be redirected.
    assert env.get("USERPROFILE") == os.environ.get("USERPROFILE")


def test_restricted_mcp_new_files_not_written_to_legacy_workspace(tmp_path):
    import zvfix_env as Z
    root = tmp_path / "ZERO-Data"
    old_workspace = tmp_path / "outside-business-project"
    old_workspace.mkdir()
    (old_workspace / ".svn").mkdir()  # Existing business repository (SVN supported).
    (old_workspace / "original.txt").write_text("old-code", encoding="utf-8")
    inst = Z.Isolated("artifact_scope_restricted", copy_live=False,
                      extra_env={"ZERO_DATA_ROOT": str(root), "MCP_MODE": "restricted",
                                 "MCP_PERMS": "file_read,file_write",
                                 "MCP_WORKSPACE": str(old_workspace)}).start()

    async def drive():
        from mcp import ClientSession, types
        from mcp.client.streamable_http import streamablehttp_client
        headers = inst.headers({"x-zero-conversation-id": "artifact-scope-restricted"})
        async with streamablehttp_client(inst.url, headers=headers, timeout=30) as streams:
            async with ClientSession(streams[0], streams[1], client_info=types.Implementation(
                    name="scope-test", version="1")) as session:
                await session.initialize()

                async def call(name, args):
                    reply = await session.call_tool(name, args)
                    assert not reply.isError, (name, reply.content)
                    return "".join(c.text for c in reply.content if hasattr(c, "text"))

                scope = json.JSONDecoder().raw_decode((await call("data_scope", {})).lstrip())[0]
                assert Path(scope["task_root"]).is_relative_to(root)
                assert Path(scope["folders"]["downloads"]).is_relative_to(root)
                await call("write_file", {"path": "generated.txt", "content": "new"})
                await call("make_dir", {"path": "generated_folder"})
                assert (Path(scope["task_root"]) / "generated.txt").read_text() == "new"
                assert (Path(scope["task_root"]) / "generated_folder").is_dir()
                assert not (old_workspace / "generated.txt").exists()
                assert not (old_workspace / "generated_folder").exists()
                # Absolute paths to newly invented folders are rejected unless they
                # are inside an existing business repository.
                unrelated = tmp_path / "unmanaged-temp" / "junk.txt"
                denied = await session.call_tool("write_file", {"path": str(unrelated), "content": "junk"})
                assert denied.isError and not unrelated.exists()
                # Explicit absolute project source creation is a valid exception.
                await call("write_file", {"path": str(old_workspace / "new-feature.cs"),
                                          "content": "class Feature {}"})
                assert (old_workspace / "new-feature.cs").is_file()
                # Existing explicitly selected project files remain readable/editable,
                # without silently migrating legitimate user source.
                result = await call("read_file", {"path": "original.txt"})
                assert "old-code" in result
                await call("edit_file", {"path": "original.txt", "old_text": "old-code",
                                         "new_text": "approved-project-edit"})
                assert (old_workspace / "original.txt").read_text() == "approved-project-edit"

    try:
        asyncio.run(drive())
    finally:
        inst.stop()
