"""联调 T1：治理库 v3、策略默认值、门禁口令（只存哈希）。

只用 tmp_path 里的新库，不打开 %LOCALAPPDATA%\\ZERO 的生产库。
失败信息里不包含口令明文。
"""
import copy
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))

import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402

TABLES = (
    "liantiao_passcodes", "liantiao_sessions", "liantiao_tasks",
    "liantiao_rejections", "mcp_clients", "mcp_client_calls",
)
V2_KEEP = ("governance_tasks", "settings", "visual_sessions")


def _require_code(value):
    if not (isinstance(value, str) and len(value) == 6 and value.isdigit()):
        raise AssertionError("口令不是 6 位数字")


def _other(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


def _require_hash(salt: str, code: str, stored: str):
    expect = hashlib.sha256(f"{salt}:{code}".encode("utf-8")).hexdigest()
    if stored != expect or len(salt) != 32 or len(stored) != 64:
        raise AssertionError("口令哈希与约定算法不一致")


def _row_for(path: str, code: str):
    for row in _rows(path, "SELECT id, salt, hash, used_by, used_at, attempts FROM liantiao_passcodes ORDER BY id"):
        expect = hashlib.sha256(f"{row['salt']}:{code}".encode("utf-8")).hexdigest()
        if expect == row["hash"]:
            return row
    raise AssertionError("库里没有对应的口令哈希")


def _require_absent(folder: Path, codes):
    files = [p for p in folder.rglob("*") if p.is_file()]
    blobs = [(p.name, p.read_bytes()) for p in files]
    for code in codes:
        needle = code.encode("utf-8")
        for name, blob in blobs:
            if needle in blob:
                raise AssertionError("数据库文件含有口令明文：" + name)
        if not blobs:
            raise AssertionError("没有可读的数据库文件")


def _fresh(tmp_path: Path) -> str:
    path = tmp_path / "governance.db"
    G.migrate(str(path), "governance")
    return str(path)


def _rows(path: str, sql: str, args=()):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def _checkpoint(path: str):
    c = sqlite3.connect(path)
    try:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        c.close()


def test_schema_v3_defaults_and_wiring():
    doc = json.loads((RES / "zero_schema.json").read_text(encoding="utf-8"))
    gov = doc["governance"]
    assert gov["version"] == 8
    v3 = next(s for s in gov["steps"] if int(s["v"]) == 3)
    sql = "\n".join(v3["sql"])
    for name in TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {name}(" in sql
        assert "CREATE INDEX IF NOT EXISTS" in sql
    v4 = next(s for s in gov["steps"] if int(s["v"]) == 4)
    assert v4["v"] == 4
    v4sql = "\n".join(v4["sql"])
    assert "session_id" in v4sql and "liantiao_parties" in v4sql and "liantiao_executors" in v4sql
    v5 = next(s for s in gov["steps"] if int(s["v"]) == 5)
    assert v5["v"] == 5
    v5sql = "\n".join(v5["sql"])
    assert "acceptance_status" in v5sql and "task_reviews" in v5sql
    assert "mcp_event_subscriptions" in v5sql and "mcp_event_outbox" in v5sql
    assert "liantiao_webhook" in v5sql
    v6 = next(s for s in gov["steps"] if s["v"] == 6)
    v7 = next(s for s in gov["steps"] if s["v"] == 7)
    v8 = gov["steps"][-1]
    assert v8["v"] == 8
    assert "tools_json" in "\n".join(v8["sql"])
    assert v7["v"] == 7
    assert "grok_session_id" in "\n".join(v7["sql"])
    assert v6["v"] == 6
    v6sql = "\n".join(v6["sql"])
    assert "continue_after_session" in v6sql and "liantiao_plans" in v6sql
    assert "submit_nonce" in v6sql and "depends_json" in v6sql
    assert "UNIQUE(idempotency_key)" not in v6sql
    defaults = doc["policy_defaults"]
    assert defaults["liantiao.enabled"] == "0"
    assert defaults["liantiao.dispatcher"] == "grok_bot"
    assert defaults["liantiao.executor"] == "grok_build"
    assert defaults["liantiao.max_parallel"] == "2"
    assert defaults["liantiao.session_minutes"] == "120"
    assert defaults["liantiao.passcode_minutes"] == "10"
    assert defaults["liantiao.workroot"] == ""
    assert defaults["liantiao.grok_exe"] == r"C:\Users\Administrator\.grok\bin\grok.exe"
    assert defaults["liantiao.proxy"] == ""
    assert defaults["liantiao.max_tasks"] == "50"
    assert defaults["liantiao.event_ttl_seconds"] == "3600"
    assert defaults["liantiao.event_attempts"] == "5"
    assert "whsec_" not in json.dumps(defaults)
    assert defaults["clients.online_minutes"] == "5"
    assert defaults["clients.auto_refresh_seconds"] == "0"
    assert [s["v"] for s in gov["steps"][:2]] == [1, 2]

    server = (RES / "server.py").read_text(encoding="utf-8")
    assert "import zero_liantiao as LT" in server
    assert "LT.register(mcp, globals())" in server
    assert "LT.sweep(log)" in server
    assert "联调模块不可用" in server
    assert "import zero_events as ZE" in server
    assert "2026-07-28" in server
    csproj = (ROOT / "src" / "ZERO" / "ZERO.csproj").read_text(encoding="utf-8")
    setup = (ROOT / "src" / "ZERO" / "Services" / "EnvironmentSetup.cs").read_text(encoding="utf-8")
    assert 'LogicalName="zero_liantiao.py"' in csproj
    assert '"zero_liantiao.py"' in setup
    import zvfix_env
    assert "zero_liantiao.py" in zvfix_env.SCRIPTS


def test_settings_bounds_and_enabled(tmp_path):
    base = LT.settings(G.DEFAULTS)
    assert base == {
        "enabled": False,
        "dispatcher": "grok_bot",
        "executor": "grok_build",
        "max_parallel": 2,
        "session_minutes": 120,
        "passcode_minutes": 10,
        "workroot": "",
        "grok_exe": r"C:\Users\Administrator\.grok\bin\grok.exe",
        "proxy": "",
        "online_minutes": 5,
        "auto_refresh_seconds": 0,
    }
    bad = dict(G.DEFAULTS)
    bad.update({
        "liantiao.enabled": "yes",
        "liantiao.dispatcher": "  ",
        "liantiao.executor": "",
        "liantiao.max_parallel": "9",
        "liantiao.session_minutes": "721",
        "liantiao.passcode_minutes": "0",
        "liantiao.workroot": "",
        "liantiao.grok_exe": " ",
        "liantiao.proxy": "",
        "clients.online_minutes": "x",
        "clients.auto_refresh_seconds": "-1",
    })
    fallen = LT.settings(bad)
    assert fallen["enabled"] is True
    assert fallen["dispatcher"] == "grok_bot" and fallen["executor"] == "grok_build"
    assert fallen["max_parallel"] == 2 and fallen["session_minutes"] == 120 and fallen["passcode_minutes"] == 10
    assert fallen["workroot"] == ""
    assert fallen["grok_exe"] == base["grok_exe"] and fallen["proxy"] == base["proxy"]
    assert fallen["online_minutes"] == 5 and fallen["auto_refresh_seconds"] == 0

    low = dict(G.DEFAULTS)
    low.update({
        "liantiao.max_parallel": "0",
        "liantiao.session_minutes": "9",
        "liantiao.passcode_minutes": "nope",
        "clients.online_minutes": "0",
    })
    again = LT.settings(low)
    assert again["max_parallel"] == 2 and again["session_minutes"] == 120
    assert again["passcode_minutes"] == 10 and again["online_minutes"] == 5

    ok = dict(G.DEFAULTS)
    ok.update({
        "liantiao.enabled": "0",
        "liantiao.dispatcher": "grok_bot",
        "liantiao.max_parallel": "1",
        "liantiao.session_minutes": "10",
        "liantiao.passcode_minutes": "15",
        "liantiao.workroot": r"D:\work",
        "clients.online_minutes": "9",
        "clients.auto_refresh_seconds": "30",
    })
    kept = LT.settings(ok)
    assert kept["enabled"] is False and kept["max_parallel"] == 1
    assert kept["session_minutes"] == 10 and kept["passcode_minutes"] == 15
    assert kept["workroot"] == r"D:\work"
    assert kept["online_minutes"] == 9 and kept["auto_refresh_seconds"] == 30
    assert LT.settings({})["max_parallel"] == 2
    assert LT.settings(None)["session_minutes"] == 120

    gov = _fresh(tmp_path)
    assert LT.register(None, {"G": G, "GOV_DB": gov}) == []
    assert LT.sweep(lambda _m: None) is None
    assert LT.enabled() is False
    G.set_policy(gov, "liantiao.enabled", "1")
    assert LT.enabled() is True
    G.set_policy(gov, "liantiao.max_parallel", "8")
    G.set_policy(gov, "liantiao.session_minutes", "720")
    live = LT.settings(G.get_policy(gov))
    assert live["enabled"] is True and live["max_parallel"] == 8 and live["session_minutes"] == 720


def test_migrate_v2_to_v3_keeps_rows_and_repeats(tmp_path):
    db = tmp_path / "governance.db"
    spec = copy.deepcopy(G.SCHEMA["governance"])
    spec["version"] = 2
    spec["steps"] = [s for s in spec["steps"] if int(s["v"]) <= 2]
    old = G.SCHEMA["governance"]
    G.SCHEMA["governance"] = spec
    try:
        assert G.migrate(str(db), "governance") == 2
    finally:
        G.SCHEMA["governance"] = old
    c = sqlite3.connect(db)
    with c:
        c.execute("INSERT INTO governance_tasks(id, kind, title, created_at, updated_at) VALUES('keep','manual_plan','保留',1,1)")
        c.execute("INSERT INTO settings(key, value, updated) VALUES('ui.stop','0',1)")
        c.execute("INSERT INTO visual_sessions(id, created_at, updated_at) VALUES('vs-keep',1,1)")
    c.close()
    logs = []
    assert G.migrate(str(db), "governance", logs.append) == 8
    assert any("已升级到 v8" in m for m in logs)
    bak = db.with_name(db.name + ".bak-v2")
    assert bak.exists()
    names = {r[0] for r in _rows(str(db), "SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(TABLES) <= names
    assert _rows(str(db), "SELECT title FROM governance_tasks")[0][0] == "保留"
    assert _rows(str(db), "SELECT value FROM settings WHERE key='ui.stop'")[0][0] == "0"
    assert _rows(str(db), "SELECT id FROM visual_sessions")[0][0] == "vs-keep"
    assert _rows(str(bak), "PRAGMA user_version")[0][0] == 2
    assert G.migrate(str(db), "governance", logs.append) == 8
    # 把版本号拨回 v2 再跑一遍：CREATE IF NOT EXISTS，已有行还在
    c = sqlite3.connect(db)
    with c:
        c.execute("PRAGMA user_version=2")
        c.execute("INSERT INTO liantiao_passcodes(salt, hash, created_at, expires_at) VALUES('ab','cd',1,2)")
    c.close()
    assert G.migrate(str(db), "governance") == 8
    assert _rows(str(db), "SELECT COUNT(*) FROM liantiao_passcodes")[0][0] == 1
    assert _rows(str(db), "SELECT COUNT(*) FROM governance_tasks")[0][0] == 1
    cols = {r[1] for r in _rows(str(db), "PRAGMA table_info(liantiao_passcodes)")}
    assert cols == {"id", "salt", "hash", "created_at", "expires_at", "used_at", "used_by", "attempts", "session_id"}


def test_passcode_once_expire_wrong_and_no_plaintext(tmp_path):
    gov = _fresh(tmp_path)
    issued = []

    none_ok, none_reason = LT.consume_passcode(gov, "000000", "nobody")
    assert none_ok is False and none_reason == "PASSCODE_NONE"

    code, _exp = LT.new_passcode(gov)
    issued.append(code)
    _require_code(code)
    row = _rows(gov, "SELECT salt, hash, created_at, expires_at, used_at, attempts FROM liantiao_passcodes")[0]
    _require_hash(row["salt"], code, row["hash"])
    if abs(float(row["expires_at"]) - float(row["created_at"]) - 600) > 0.001:
        raise AssertionError("口令有效期不是 10 分钟")
    if row["used_at"] is not None or int(row["attempts"]) != 0:
        raise AssertionError("新口令不应带使用标记")

    wrong = _other(code)
    for i in range(4):
        ok, reason = LT.consume_passcode(gov, wrong, "tester")
        assert ok is False and reason == "PASSCODE_WRONG"
        attempts = int(_rows(gov, "SELECT attempts FROM liantiao_passcodes")[0]["attempts"])
        if attempts != i + 1:
            raise AssertionError("错误次数没有累计")
    ok, reason = LT.consume_passcode(gov, wrong, "tester")
    assert ok is False and reason == "PASSCODE_WRONG"
    locked = _rows(gov, "SELECT used_at, used_by, attempts FROM liantiao_passcodes")[0]
    if locked["used_by"] != "locked" or locked["used_at"] is None or int(locked["attempts"]) != 5:
        raise AssertionError("错误满 5 次后口令应作废")
    ok, reason = LT.consume_passcode(gov, code, "tester")
    assert ok is False and reason == "PASSCODE_USED"

    code2, _exp2 = LT.new_passcode(gov)
    issued.append(code2)
    _require_code(code2)
    code2b, _exp2b = LT.new_passcode(gov)
    issued.append(code2b)
    _require_code(code2b)
    if _row_for(gov, code2)["used_by"] != "superseded":
        raise AssertionError("重新生成应作废上一条未使用口令")
    ok, reason = LT.consume_passcode(gov, code2, "grok")
    assert ok is False and reason == "PASSCODE_USED"
    ok, reason = LT.consume_passcode(gov, code2b, "grok")
    assert ok is True and reason == ""
    used = _rows(gov, "SELECT used_by FROM liantiao_passcodes ORDER BY id DESC")[0]
    if used["used_by"] != "grok":
        raise AssertionError("成功消费后应记下使用方")
    ok, reason = LT.consume_passcode(gov, code2b, "grok")
    assert ok is False and reason == "PASSCODE_USED"

    code3, _exp3 = LT.new_passcode(gov)
    issued.append(code3)
    _require_code(code3)
    c = sqlite3.connect(gov)
    with c:
        c.execute("UPDATE liantiao_passcodes SET expires_at=? WHERE used_at IS NULL", (0,))
    c.close()
    ok, reason = LT.consume_passcode(gov, code3, "grok")
    assert ok is False and reason == "PASSCODE_EXPIRED"
    still = _rows(gov, "SELECT used_at FROM liantiao_passcodes WHERE used_at IS NULL")
    if len(still) != 1:
        raise AssertionError("过期口令应保持未使用，以便继续返回过期")
    ok, reason = LT.consume_passcode(gov, code3, "grok")
    assert ok is False and reason == "PASSCODE_EXPIRED"

    _checkpoint(gov)
    _require_absent(tmp_path, issued)
    hashes = [r[0] for r in _rows(gov, "SELECT hash FROM liantiao_passcodes")]
    blob = Path(gov).read_bytes()
    if not hashes or not all(h.encode("ascii") in blob for h in hashes):
        raise AssertionError("哈希未落在数据库文件里，明文检查不可靠")


def test_passcode_minutes_changes_expiry(tmp_path):
    gov = _fresh(tmp_path)
    G.set_policy(gov, "liantiao.passcode_minutes", "15")
    code, _exp = LT.new_passcode(gov)
    _require_code(code)
    row = _rows(gov, "SELECT salt, hash, created_at, expires_at FROM liantiao_passcodes")[0]
    _require_hash(row["salt"], code, row["hash"])
    if abs(float(row["expires_at"]) - float(row["created_at"]) - 900) > 0.001:
        raise AssertionError("口令有效期没有跟随 passcode_minutes")
    _checkpoint(gov)
    _require_absent(tmp_path, [code])
