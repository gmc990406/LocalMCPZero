"""阶段 4：Web GIS（离线 Leaflet 夹具 tests/fixtures/webgis）真实 CDP 输入 + 业务后置状态（T026），
浏览器崩溃后的视觉会话恢复上限（T027 网页部分）。浏览器无头运行，不抢前台。"""
import functools
import http.server
import threading

import pytest
import zvfix_env as Z
from s2util import crash_browser, devtools_ports
from s3util import A, events, observe, session_row, v, wait_state

FIXTURE = Z.REPO / "tests" / "fixtures" / "webgis"


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def gis_site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(FIXTURE)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/index.html"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(scope="module")
def ginst():
    i = Z.Isolated("stage4_webgis").start()
    yield i
    i.stop()


def _step(inst, sid, action, **kw):
    return v(inst, "visual_step", dict(visual_session_id=sid, action=action, **kw))


def _gis(inst, sid):
    o, _ = observe(inst, sid, include="status,tree")
    assert o.get("gis_state"), o
    return o["gis_state"]


def test_t026_webgis_canvas_real_input(ginst, gis_site):
    b = v(ginst, "browser_open", {"url": gis_site})
    sid = v(ginst, "visual_start", {"goal": "T026 Web GIS 画布", "browser_session": b["browser_session"]})["visual_session_id"]
    try:
        o, png = observe(ginst, sid)
        assert png and o["capture"]["freshness"] == "trusted" and o["viewport"]["width"] > 400
        g0 = o["gis_state"]
        assert g0["features"] == 0 and g0["zoom"] == 0 and g0["trusted_inputs"] == 0
        log = {"baseline": g0}
        # 标点：真实 CDP 鼠标事件点击地图画布，后置条件读业务状态（要素数）
        _step(ginst, sid, "click", selector="#mode-marker", expected="text ~= mode=marker", expected_selector="#status")
        r = _step(ginst, sid, "canvas_click", selector="#map", x=200, y=150, expected="gis_features = 1")
        assert r["verified"] and r["result"]["viewport_point"]
        # 绘制面：三次单击 + 双击结束（双击的重复顶点由页面去重）→ 要素 2
        _step(ginst, sid, "click", selector="#mode-draw", expected="text ~= mode=draw", expected_selector="#status")
        for i, (x, y) in enumerate(((320, 100), (440, 100), (440, 220)), 1):
            _step(ginst, sid, "canvas_click", selector="#map", x=x, y=y, expected=f"text ~= drawing={i}", expected_selector="#status")
        _step(ginst, sid, "canvas_dblclick", selector="#map", x=320, y=220, expected="gis_features = 2")
        g1 = _gis(ginst, sid)
        assert g1["polygons"] == 1 and g1["points"] == 1 and g1["drawing"] == 0
        log["after_draw"] = g1
        # 撤销
        _step(ginst, sid, "click", selector="#undo", expected="gis_features = 1")
        assert _gis(ginst, sid)["polygons"] == 0
        # 拖动平移（画面应变化，中心点改变）
        _step(ginst, sid, "click", selector="#mode-pan", expected="text ~= mode=pan", expected_selector="#status")
        _step(ginst, sid, "canvas_drag", selector="#map", x=300, y=200, value="180,140", expected="screenshot_delta")
        g2 = _gis(ginst, sid)
        assert g2["center"] != g0["center"], (g0, g2)
        log["after_drag"] = g2
        # 滚轮缩放
        _step(ginst, sid, "canvas_wheel", selector="#map", x=300, y=200, value="-300")
        g3 = None
        for _ in range(10):
            g3 = _gis(ginst, sid)
            if g3["zoom"] != g2["zoom"]:
                break
        assert g3["zoom"] > g2["zoom"], (g2, g3)
        log["after_wheel"] = g3
        # 三维视图切换
        _step(ginst, sid, "click", selector="#toggle-3d", expected="text ~= 3d=true", expected_selector="#status")
        g4 = _gis(ginst, sid)
        assert g4["view3d"] is True
        # 全部是浏览器认可的真实输入（isTrusted），没有脚本合成事件
        assert g4["trusted_inputs"] >= 10 and g4["untrusted_inputs"] == 0, g4
        log["final"] = g4
        out, png2 = observe(ginst, sid, include="status,screenshot")
        f = v(ginst, "visual_finish", {"visual_session_id": sid, "outcome": "completed", "summary": "Web GIS 画布标点/绘制/撤销/平移/缩放/三维",
                                        "evidence": f"gis_state={g4}; screenshot={out['capture']['file']}"})
        assert f["state"] == "completed"
        evs = events(ginst, sid)
        assert all(e["reason"] and e["trigger"] and e["source"] and e["actor"] for e in evs)
        row = session_row(ginst, sid)
        Z.save_artifact("t026_webgis.json", {"session": sid, "gis": log, "steps": row["op_count"], "events": len(evs),
                                             "final_screenshot": out["capture"]["file"]})
        (Z.ARTIFACTS / "t026_webgis_final.png").write_bytes(png2)
    finally:
        ginst.call("browser_close", {"browser_session": b["browser_session"]}, headers=A)


def test_t027_browser_crash_visual_recovery(ginst, gis_site):
    b = v(ginst, "browser_open", {"url": gis_site})
    sid = v(ginst, "visual_start", {"goal": "T027 浏览器崩溃", "browser_session": b["browser_session"]})["visual_session_id"]
    observe(ginst, sid, include="status")
    ports = devtools_ports(ginst)
    assert ports, "隔离实例的浏览器 DevTools 端口"
    how = crash_browser(next(iter(ports.values())), methods=("Browser.close",))
    e = v(ginst, "visual_observe", {"visual_session_id": sid, "include": "status"}, ok=False)
    assert e["code"] in ("BROWSER_CRASHED", "BROWSER_CLOSED", "BROWSER_SESSION_NOT_FOUND"), e
    row = wait_state(ginst, sid, {"suspected_disconnected"}, timeout=15)
    assert row["state"] == "suspected_disconnected" and row["last_error_code"] == "BROWSER_LOST"
    assert row["recovery_strategy"] == "reopen_browser"
    # 不自动重开浏览器、不重放：动作直接要求先观察
    e2 = v(ginst, "visual_step", {"visual_session_id": sid, "action": "canvas_click", "selector": "#map", "x": 10, "y": 10}, ok=False)
    assert e2["code"] == "OBSERVE_REQUIRED"
    Z.save_artifact("t027_browser_crash.json", {"session": sid, "crash": how, "observe_error": e["code"],
                                                "row": {k: row[k] for k in ("state", "last_error_code", "recovery_strategy")},
                                                "step_after": e2["code"]})
