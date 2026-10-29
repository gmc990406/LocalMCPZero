"""阶段 3：治理库 v1→v2 迁移（新增 visual_sessions / visual_events / visual_observations）。
只在隔离副本上执行：生产库用 SQLite 只读在线备份复制出来，绝不写生产库、绝不 DROP。"""
import copy
import importlib
import shutil
import sqlite3
import sys

import pytest
import zvfix_env as Z

V1_TABLES = ("governance_tasks", "task_events", "settings", "ui_grants", "ui_requests", "ui_locks", "ui_actions", "scan_runs")
V2_TABLES = ("visual_sessions", "visual_events", "visual_observations")


@pytest.fixture(scope="module")
def G():
    work = Z.env_root() / "stage3_migration"
    shutil.rmtree(work, ignore_errors=True)
    (work / "rt").mkdir(parents=True)
    for f in ("zero_gov.py", "zero_schema.json"):
        shutil.copy2(Z.RESOURCES / f, work / "rt" / f)
    sys.path.insert(0, str(work / "rt"))
    try:
        g = importlib.reload(importlib.import_module("zero_gov"))
    finally:
        sys.path.remove(str(work / "rt"))
    g._work = work
    return g


def _q(path, sql):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def _snap(path):
    tables = {r[0] for r in _q(path, "SELECT name FROM sqlite_master WHERE type='table'")}
    counts = {t: _q(path, f"SELECT COUNT(*) FROM {t}")[0][0] for t in V1_TABLES if t in tables}
    return {"user_version": _q(path, "PRAGMA user_version")[0][0], "tables": sorted(tables), "counts": counts}


def _make_v1(G, path):
    """按 v1 规则建库（等同 48c6e79 的 zero_schema governance v1）并写入样例数据"""
    spec = copy.deepcopy(G.SCHEMA["governance"])
    spec["version"] = 1
    spec["steps"] = [s for s in spec["steps"] if int(s["v"]) <= 1]
    old = G.SCHEMA["governance"]
    G.SCHEMA["governance"] = spec
    try:
        G.migrate(str(path), "governance")
    finally:
        G.SCHEMA["governance"] = old
    c = sqlite3.connect(str(path))
    with c:
        c.execute("INSERT INTO governance_tasks(id, kind, title, created_at, updated_at) VALUES('v1task','manual_plan','v1 样例',1,1)")
        c.execute("INSERT INTO task_events(task_id, ts, event) VALUES('v1task',1,'created')")
        c.execute("INSERT INTO settings(key, value) VALUES('ui.observe_mode.full','all')")
    c.close()


def _check_upgrade(G, db, label):
    # 目标版本跟 zero_schema 走（联调把 governance 升到 v3 之后，v1 仍应一次升到最新，并保留 v2 表）
    target = int(G.SCHEMA["governance"]["version"])
    before = _snap(db)
    assert before["user_version"] == 1 and not set(V2_TABLES) & set(before["tables"])
    logs = []
    assert G.migrate(str(db), "governance", logs.append) == target
    after = _snap(db)
    bak = db.with_name(db.name + ".bak-v1")
    assert bak.exists(), "升级前必须备份"
    assert _q(bak, "PRAGMA integrity_check")[0][0] == "ok" and _snap(bak) == before, "备份完整且与升级前一致"
    assert _q(db, "PRAGMA integrity_check")[0][0] == "ok"
    assert after["user_version"] == target and set(V2_TABLES) <= set(after["tables"])
    assert after["counts"] == before["counts"], "v1 表数据不能变化"
    assert set(before["tables"]) <= set(after["tables"]), "不能删除任何表"
    assert any("integrity_check=ok" in m for m in logs) and any(f"已升级到 v{target}" in m for m in logs)
    # 再次迁移：幂等，不重复备份
    mt = bak.stat().st_mtime
    assert G.migrate(str(db), "governance", logs.append) == target and bak.stat().st_mtime == mt
    ev = {"label": label, "db": str(db), "backup": str(bak), "before": before, "after": after, "log": logs,
          "backup_integrity": "ok", "migrated_integrity": "ok"}
    Z.save_artifact(f"stage3_migration_{label}.json", ev)
    return ev


def test_migrate_synthetic_v1(G):
    db = G._work / "synthetic" / "governance.db"
    db.parent.mkdir(parents=True)
    _make_v1(G, db)
    _check_upgrade(G, db, "synthetic")


def test_migrate_live_copy(G):
    live = Z.live_data_dir() / "governance.db"
    if not live.exists():
        pytest.skip("本机没有生产治理库")
    db = G._work / "live_copy" / "governance.db"
    Z._backup(live, db)        # 只读在线备份；生产库不改动
    if _snap(db)["user_version"] != 1:
        pytest.skip(f"生产库副本 user_version={_snap(db)['user_version']}，不是 v1")
    _check_upgrade(G, db, "live_copy")


def test_migrate_failure_rolls_back(G):
    db = G._work / "rollback" / "governance.db"
    db.parent.mkdir(parents=True)
    _make_v1(G, db)
    before = _snap(db)
    bad = copy.deepcopy(G.SCHEMA["governance"])
    bad["steps"][-1]["sql"] = bad["steps"][-1]["sql"][:3] + ["CREATE TABLE broken_syntax("]
    old = G.SCHEMA["governance"]
    G.SCHEMA["governance"] = bad
    try:
        with pytest.raises(sqlite3.OperationalError):
            G.migrate(str(db), "governance")
    finally:
        G.SCHEMA["governance"] = old
    after = _snap(db)
    assert after == before, "迁移失败必须整体回滚（user_version 仍为 1，没有半建的 visual_* 表）"
    assert _q(db, "PRAGMA integrity_check")[0][0] == "ok"
    Z.save_artifact("stage3_migration_rollback.json", {"before": before, "after": after})
