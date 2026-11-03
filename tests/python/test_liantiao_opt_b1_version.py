"""B1-E：zero_version、opt 写保护、无会话能力视图、expires_at、默认价格表。"""
import ast
import hashlib
import json
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import zero_liantiao as LT  # noqa: E402
import zero_version as ZV  # noqa: E402
import zvfix_env as Z  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_grok.cmd"
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_NOWIN = 0x08000000


def _sha12(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def _body(result) -> dict:
    text = "\n".join(getattr(c, "text", "") or "" for c in (result.content or []) if getattr(c, "type", "") == "text")
    i = text.find("{")
    if i < 0:
        return {"ok": False, "code": "NO_JSON", "message": text[:400]}
    try:
        return json.JSONDecoder().raw_decode(text[i:])[0]
    except json.JSONDecodeError:
        return {"ok": False, "code": "BAD_JSON", "message": text[:400]}


def _text(result) -> str:
    return "\n".join(getattr(c, "text", "") or "" for c in (result.content or []) if getattr(c, "type", "") == "text")


def _show(body, secret: str = "") -> str:
    text = json.dumps(body, ensure_ascii=False, default=str)
    if secret and len(secret) >= 4:
        text = text.replace(secret, "***")
    return text[:700]


def _recase_opt(path: Path) -> str:
    text = str(path)
    for key, repl in (("\\liantiao\\opt", "\\Liantiao\\OPT"), ("/liantiao/opt", "/Liantiao/OPT")):
        idx = text.lower().rfind(key)
        if idx >= 0:
            return text[:idx] + repl + text[idx + len(key):]
    raise AssertionError(text)


def _assign_tuple(path: Path, name: str, key: str) -> tuple:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(getattr(t, "id", "") == name for t in node.targets):
            continue
        for item_key, val in zip(node.value.keys, node.value.values):
            if getattr(item_key, "value", None) != key:
                continue
            return tuple(elt.value for elt in val.elts)
    raise AssertionError(f"没有找到 {name}[{key}]")


def test_opt_path_blocks_dotdot_and_case(tmp_path):
    root = tmp_path / "App" / "ZERO-Data"
    opt = root / "liantiao" / "opt"
    opt.mkdir(parents=True)
    assert ZV.is_opt_protected(opt / "prices.json", root)
    assert ZV.is_opt_protected(opt / "nested" / ".." / "prices.json", root)
    assert ZV.is_opt_protected(root / "liantiao" / "other" / ".." / "opt" / "a.json", root)
    assert ZV.is_opt_protected(Path(_recase_opt(opt / "Prices.JSON")), root)
    assert not ZV.is_opt_protected(opt / ".." / "notes.txt", root)
    assert not ZV.is_opt_protected(root / "liantiao" / "opt_backup" / "a.json", root)
    assert not ZV.is_opt_protected(tmp_path / "elsewhere" / "prices.json", root)
    custom = tmp_path / "custom-root"
    assert ZV.is_opt_protected(custom / "liantiao" / "opt" / "a.json", custom)
    assert not ZV.is_opt_protected(custom / "liantiao" / "other" / "a.json", custom)


def test_estimate_cost_uses_builtin_prices_until_user_writes_file(tmp_path):
    cal = json.loads((ROOT / "tests" / "isolated" / "prices.calibrated.json").read_text(encoding="utf-8"))
    doc = LT.default_prices_document()
    assert doc["models"]["grok-4.7-build"] == cal["models"]["grok-4.7-build"]
    assert "uncalibrated" in doc["notes"]["cache_creation"].lower()
    usage = {
        "input_tokens": 1_000_000,
        "cache_read_input_tokens": 2_000_000,
        "cache_creation_input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
        "reasoning_tokens": 400_000,
    }
    expect = 0.68 + 0.34 + 0.68 + 2.04
    got = LT.estimate_cost(usage, root=tmp_path)
    assert abs(got - expect) < 1e-9
    assert LT.load_prices(tmp_path)[1] == "default"
    assert not (tmp_path / "liantiao" / "opt" / "prices.json").exists()
    opt = tmp_path / "liantiao" / "opt"
    opt.mkdir(parents=True)
    (opt / "prices.json").write_text(json.dumps({
        "models": {"grok-4.7-build": {"input": 1, "cache_read": 1, "cache_creation": 1, "output": 1}}
    }), encoding="utf-8")
    assert LT.load_prices(tmp_path)[1] == "file"
    assert abs(LT.estimate_cost(usage, root=tmp_path) - 5.0) < 1e-9
    script = ROOT / "tools" / "write_default_prices.py"
    dest = tmp_path / "out" / "prices.json"
    proc = subprocess.run(
        [sys.executable, str(script), str(dest)],
        check=False, capture_output=True, text=True, creationflags=_NOWIN,
    )
    assert proc.returncode == 0, proc.stderr
    written = json.loads(dest.read_text(encoding="utf-8"))
    assert written["models"]["grok-4.7-build"]["cache_creation"] == 0.68
    assert "uncalibrated" in written["notes"]["cache_creation"].lower()
    usage_only = subprocess.run(
        [sys.executable, str(script)],
        check=False, capture_output=True, text=True, creationflags=_NOWIN,
    )
    assert usage_only.returncode == 2
    assert "OPT_PROTECTED" in LT._HINTS
    assert "OPT_PROTECTED" in LT._RULES
    assert "OPT_PROTECTED" in (ROOT / "docs" / "liantiao_error_codes.md").read_text(encoding="utf-8")


def test_version_module_is_packaged():
    csproj = (ROOT / "src" / "ZERO" / "ZERO.csproj").read_text(encoding="utf-8")
    setup = (ROOT / "src" / "ZERO" / "Services" / "EnvironmentSetup.cs").read_text(encoding="utf-8")
    perms = (ROOT / "src" / "ZERO" / "Services" / "Permissions.cs").read_text(encoding="utf-8")
    assert 'LogicalName="zero_version.py"' in csproj
    assert 'LogicalName="zero_build_info.json"' in csproj
    assert "GenerateZeroBuildInfo" in csproj
    assert '"zero_version.py"' in setup
    assert '"zero_build_info.json"' in setup
    assert "zero_version.py" in Z.SCRIPTS
    assert "zero_build_info.json" in Z.OPTIONAL_SCRIPTS
    assert "zero_build_info.json" in (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "zero_version" in perms
    tools = _assign_tuple(RES / "server.py", "PERM_TOOLS", "file_read")
    assert "zero_version" in tools
    assert "data_scope" in tools


def _reject(inst, tool: str, args: dict):
    result = inst.call(tool, args)
    body = _body(result)
    assert result.isError and body.get("code") == "OPT_PROTECTED", _show(body)
    return body


def test_zero_version_opt_guard_and_minimal_capabilities(tmp_path):
    inst = Z.Isolated(
        "b1e_version",
        policy={
            "liantiao.enabled": "1",
            "liantiao.grok_exe": str(FAKE),
            "liantiao.workroot": str(tmp_path),
            "liantiao.session_minutes": "30",
        },
        extra_env={"LIANTIAO_FAKE_SLEEP": "0", "LIANTIAO_FAKE_MODE": "ok"},
    ).start()
    try:
        ver = _body(inst.call("zero_version", {}))
        assert ver.get("ok") is True, _show(ver)
        assert ver.get("git_commit")
        assert isinstance(ver.get("scripts"), dict) and "server.py" in ver["scripts"]
        assert ver["scripts"]["server.py"] == _sha12(inst.runtime / "server.py")
        assert ver["scripts"]["zero_liantiao.py"] == _sha12(inst.runtime / "zero_liantiao.py")
        assert len(ver["scripts"]["zero_version.py"]) == 12
        assert ver.get("opt") == {}
        assert ver.get("opt_changed") is False
        assert ver.get("enforcement") == {"default": "warn"}
        assert ver.get("enforcement_default") is True
        info_file = RES / "zero_build_info.json"
        if info_file.is_file():
            disk = json.loads(info_file.read_text(encoding="utf-8-sig"))
            assert ver.get("git_commit") == disk.get("git_commit")
            assert ver.get("build_time") == disk.get("build_time")
        else:
            assert ver.get("git_commit") == "unknown"
        status = _body(inst.call("zero_runtime_status", {}))
        assert status.get("ok") is True and isinstance(status.get("version"), dict), _show(status)
        assert status["version"].get("git_commit") == ver.get("git_commit")
        minimal = _body(inst.call("liantiao_capabilities", {}))
        assert minimal.get("ok") is True and minimal.get("view") == "minimal", _show(minimal)
        assert minimal.get("enforcement") == {"default": "warn"}
        assert minimal.get("enforcement_default") is True
        assert isinstance(minimal.get("version"), dict) and minimal["version"].get("git_commit")
        tools = minimal.get("tools") or {}
        assert tools.get("count") == len(tools.get("names") or [])
        assert "zero_version" in tools["names"] and "liantiao_capabilities" in tools["names"]
        again = _body(inst.call("liantiao_capabilities", {"session_id": ""}))
        assert again.get("ok") is True and again.get("view") == "minimal", _show(again)

        opt = inst.root / "ZERO-Data" / "liantiao" / "opt"
        outside = opt / ".." / "allowed.txt"
        wrote = inst.call("write_file", {"path": str(outside), "content": "ok\n"})
        assert not wrote.isError, _text(wrote)[:400]
        assert (opt.parent / "allowed.txt").read_text(encoding="utf-8") == "ok\n"
        assert not (opt / "allowed.txt").exists()

        _reject(inst, "write_file", {"path": str(opt / "context_chain.json"), "content": "no\n"})
        assert not (opt / "context_chain.json").exists()
        dotted = opt / "nested" / ".." / "budget.json"
        _reject(inst, "write_file", {"path": str(dotted), "content": "no\n"})
        assert not (opt / "budget.json").exists()
        _reject(inst, "write_file", {"path": _recase_opt(opt / "enforcement.json"), "content": "no\n"})
        assert not (opt / "enforcement.json").exists()
        _reject(inst, "make_dir", {"path": str(opt / "made")})
        assert not (opt / "made").exists()

        opt.mkdir(parents=True, exist_ok=True)
        prices = opt / "prices.json"
        prices.write_text("alpha\n", encoding="utf-8")
        _reject(inst, "edit_file", {"path": str(prices), "old_text": "alpha", "new_text": "beta"})
        assert prices.read_text(encoding="utf-8") == "alpha\n"
        cased_edit = _recase_opt(prices)
        _reject(inst, "edit_file", {"path": cased_edit, "old_text": "alpha", "new_text": "beta"})
        assert prices.read_text(encoding="utf-8") == "alpha\n"

        target = opt / "accept_allow.json"
        command = (
            "New-Item -ItemType Directory -Force -Path '" + str(opt) + "' | Out-Null; "
            "Set-Content -LiteralPath '" + str(target) + "' -Value '{\"from\":\"shell\"}' -Encoding Ascii"
        )
        ran = inst.call("run_command", {"command": command, "timeout_seconds": 40})
        assert not ran.isError and target.is_file(), _text(ran)[:500]
        changed = _body(inst.call("zero_version", {}))
        assert changed.get("opt_changed") is True, _show(changed)
        assert changed.get("opt", {}).get("accept_allow.json") == _sha12(target)
        assert "prices.json" in changed.get("opt", {})
        deadline = time.time() + 5
        log = ""
        while time.time() < deadline:
            log = inst.log_text()
            if "opt 配置哈希已变化" in log:
                break
            time.sleep(0.1)
        assert "告警" in log and "opt 配置哈希已变化" in log
        stable = _body(inst.call("zero_version", {}))
        assert stable.get("opt_changed") is False, _show(stable)
        (opt / "enforcement.json").write_text('{"default":"halt","note":"user"}', encoding="utf-8")
        enf = _body(inst.call("zero_version", {}))
        assert enf.get("opt_changed") is True, _show(enf)
        assert enf.get("enforcement_default") is False
        assert enf.get("enforcement", {}).get("default") == "halt"
        assert inst.log_text().count("opt 配置哈希已变化") >= 2
    finally:
        inst.stop()


def _probe_box():
    box = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                body = {}
            box["nonce"] = str(body.get("nonce") or "")
            self.send_response(204)
            self.end_headers()

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, box


def test_capabilities_session_has_expires_at(tmp_path):
    inst = Z.Isolated(
        "b1e_expires",
        policy={
            "liantiao.enabled": "1",
            "liantiao.grok_exe": str(FAKE),
            "liantiao.workroot": str(tmp_path),
            "liantiao.session_minutes": "30",
        },
        extra_env={"LIANTIAO_FAKE_SLEEP": "0", "LIANTIAO_FAKE_MODE": "ok"},
    ).start()
    secret = ""
    httpd = None
    try:
        _sid, secret, _exp = LT.begin_coordination(str(inst.data / "governance.db"))
        httpd, box = _probe_box()
        headers = {"x-zero-conversation-id": "b1e-expires"}
        url = f"http://127.0.0.1:{httpd.server_address[1]}/probe"
        opened = inst.call("liantiao_bind", {"code": secret, "callback_url": url}, headers=headers)
        body = _body(opened)
        assert not opened.isError and body.get("ok") and body.get("session_id"), _show(body, secret)
        sid = body["session_id"]
        if not body.get("released"):
            assert box.get("nonce"), "回调没有收到探测编号"
            acked = inst.call("liantiao_probe_ack", {"session_id": sid, "nonce": box["nonce"]}, headers=headers)
            got = _body(acked)
            assert not acked.isError and got.get("released"), _show(got, secret)
        view = _body(inst.call("liantiao_capabilities", {"session_id": sid}, headers=headers))
        assert view.get("ok") is True and view.get("view") != "minimal", _show(view, secret)
        assert _ISO.fullmatch(view.get("expires_at") or ""), _show(view, secret)
        row = inst.gov("SELECT expires_at FROM liantiao_sessions WHERE id=?", (sid,))
        assert row, sid
        import datetime
        expect = datetime.datetime.fromtimestamp(float(row[0]["expires_at"]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert view["expires_at"] == expect
        assert secret not in _show(view, secret)
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        inst.stop()
