"""追加 X2：任务超时清扫（A2）。独立于 14 天维护周期：租约过期 1 分钟内状态变为「已超时/疑似遗弃」；
宽限期内原执行者仍可 task_complete；history_note 提示未结束的任务；宽限期过后 task_handle 作废。"""
import json
import time

import pytest
import zvfix_env as Z
from s2util import ok_of

H = {"X-ZERO-Conversation-Id": "zvfix-x2"}


@pytest.fixture(scope="module")
def x2():
    i = Z.Isolated("addendum_x2", policy={"task.expiry_sweep_seconds": "2", "task.expiry_grace_minutes": "30"}).start()
    yield i
    i.stop()


def _task(inst, tid):
    return inst.gov("SELECT state, lease_token, lease_until, last_error FROM governance_tasks WHERE id=?", (tid,))[0]


def _wait(inst, tid, pred, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        r = _task(inst, tid)
        if pred(r):
            return r, time.time()
        time.sleep(0.5)
    return _task(inst, tid), time.time()


def test_x2_expiry_within_a_minute_and_complete_in_grace(x2):
    t = ok_of(x2.call("task_create", {"title": "X2 超时任务", "kind": "manual_plan"}, headers=H))
    tid, handle = t["task_id"], t["task_handle"]
    assert _task(x2, tid)["state"] == "running"
    t_exp = time.time()
    x2.gov_write("UPDATE governance_tasks SET lease_until=? WHERE id=?", (t_exp - 1, tid))
    r, t_seen = _wait(x2, tid, lambda r: r["state"] == "abandoned")
    assert r["state"] == "abandoned" and t_seen - t_exp < 60, "租约过期 1 分钟内必须变为已超时/疑似遗弃"
    assert r["lease_token"], "宽限期内保留 task_handle"
    st = ok_of(x2.call("task_get", {"task_id": tid}, headers=H))["data"]
    assert st["state"] == "abandoned" and "进行中" not in str(st)
    note = Z.text_of(x2.call("history_note", {"title": "X2", "summary": "检查未结束任务提示"}, headers=H))
    assert "你有未结束的任务" in note and tid in note
    done = ok_of(x2.call("task_complete", {"task_id": tid, "task_handle": handle, "result": "宽限期内完成", "evidence": "X2"}, headers=H))
    assert done["data"].get("completed_in_grace") is True and _task(x2, tid)["state"] == "completed"
    Z.save_artifact("x2_expiry.json", {"task": t["task_id"], "abandoned_after_s": round(t_seen - t_exp, 2), "task_get": st,
                                       "note_has_hint": True, "complete": done})


def test_x2_grace_expired_invalidates_handle(x2):
    t = ok_of(x2.call("task_create", {"title": "X2 宽限期过后", "kind": "manual_plan"}, headers=H))
    tid, handle = t["task_id"], t["task_handle"]
    x2.gov_write("UPDATE governance_tasks SET lease_until=? WHERE id=?", (time.time() - 31 * 60, tid))
    r, _ = _wait(x2, tid, lambda r: r["state"] == "abandoned" and not r["lease_token"])
    assert r["state"] == "abandoned" and r["lease_token"] == ""
    e = json.loads(Z.text_of(x2.call("task_complete", {"task_id": tid, "task_handle": handle, "result": "太晚了"}, headers=H)))
    assert e["ok"] is False and e["code"] == "LEASE_EXPIRED" and "宽限期" in e["message"], e
    ev = x2.gov("SELECT event FROM task_events WHERE task_id=? ORDER BY id", (tid,))
    assert [x["event"] for x in ev][-2:] == ["lease_expired", "grace_expired"]
    Z.save_artifact("x2_grace_expired.json", {"task": tid, "error": e, "events": ev})
