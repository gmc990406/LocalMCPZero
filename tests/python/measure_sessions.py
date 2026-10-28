"""阶段 0：测量客户端实际发送的会话标识（只读快照 live history.db，只输出聚合统计，不输出 Token/正文）"""
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zvfix_env as Z  # noqa: E402


def main():
    snap = Path(tempfile.mkdtemp(prefix="zvfix_sess_")) / "history.db"
    Z._backup(Z.live_data_dir() / "history.db", snap)
    c = sqlite3.connect(str(snap))
    out = {}
    cols = [r[1] for r in c.execute("PRAGMA table_info(conversations)")]
    out["conversation_columns"] = cols
    out["calls_total_7d"] = c.execute("SELECT COUNT(*) FROM calls WHERE ts >= strftime('%s','now') - 7*86400").fetchone()[0]
    out["calls_with_session_7d"] = c.execute("SELECT COUNT(*) FROM calls WHERE session_id!='' AND ts >= strftime('%s','now') - 7*86400").fetchone()[0]
    rows = c.execute("""SELECT client,
        SUM(CASE WHEN upstream_id!='' THEN 1 ELSE 0 END),
        SUM(CASE WHEN session_id!='' THEN 1 ELSE 0 END),
        SUM(CASE WHEN upstream_id LIKE 'zero:%' THEN 1 ELSE 0 END),
        COUNT(*)
        FROM conversations WHERE updated >= strftime('%s','now') - 7*86400 GROUP BY client ORDER BY 5 DESC""").fetchall()
    out["by_client_7d"] = [{"client": r[0], "with_upstream(openai/zero)": r[1], "with_mcp_session": r[2],
                            "with_zero_conv": r[3], "conversations": r[4]} for r in rows]
    # 每个 MCP 会话平均承载多少次调用：≈1 说明客户端每次调用都新建会话（无法靠 mcp-session-id 绑定浏览器）
    r = c.execute("""SELECT COUNT(DISTINCT session_id), COUNT(*) FROM calls
        WHERE session_id!='' AND ts >= strftime('%s','now') - 7*86400""").fetchone()
    out["distinct_sessions_7d"], out["session_calls_7d"] = r
    r = c.execute("""SELECT COUNT(*) FROM calls k JOIN conversations v ON v.id=k.conv_id
        WHERE v.upstream_id!='' AND k.ts >= strftime('%s','now') - 7*86400""").fetchone()
    out["calls_with_upstream_7d"] = r[0]
    pref = c.execute("SELECT substr(session_id,1,3) p, COUNT(*) FROM calls WHERE session_id!='' GROUP BY p").fetchall()
    out["session_id_prefixes"] = dict(pref)
    up = c.execute("SELECT substr(upstream_id,1,instr(upstream_id,':')) p, COUNT(*) FROM conversations WHERE upstream_id!='' GROUP BY p").fetchall()
    out["upstream_id_kinds"] = dict(up)
    c.close()
    print(json.dumps(out, ensure_ascii=False, indent=1))
    Z.save_artifact("session_measure.json", out)


if __name__ == "__main__":
    main()
