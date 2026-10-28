"""阶段 3/4 用的 Win32 测试窗口（独立进程，绝不激活、不抢前台）。

窗口：标题「ZVFIX 视觉测试窗口」，类名 ZvfixVisualFixture，含
  Edit（AutomationId 1001）、按钮「确定」（1002，点击后标签变成「已点击 N」）、标签（1003）、复选框「选项」（1004）。
以 WS_EX_NOACTIVATE + SW_SHOWNOACTIVATE 显示，并放在虚拟屏幕之外（PrintWindow 仍可截图），不影响用户桌面。
标准输入逐行接收命令，标准输出逐行返回 JSON：
  info | move x y w h | shift dx dy | minimize | show | close | reopen | hang <秒> | quit
"""
import ctypes
import ctypes.wintypes as W
import json
import sys
import threading

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
u32.DefWindowProcW.argtypes = (W.HWND, W.UINT, W.WPARAM, W.LPARAM)
u32.DefWindowProcW.restype = LRESULT
u32.CreateWindowExW.argtypes = (W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID)
u32.CreateWindowExW.restype = W.HWND
u32.SetWindowTextW.argtypes = (W.HWND, W.LPCWSTR)
u32.GetDlgItem.argtypes = (W.HWND, ctypes.c_int)
u32.GetDlgItem.restype = W.HWND
u32.SetWindowPos.argtypes = (W.HWND, W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.UINT)
u32.ShowWindow.argtypes = (W.HWND, ctypes.c_int)
u32.PostMessageW.argtypes = (W.HWND, W.UINT, W.WPARAM, W.LPARAM)
u32.DestroyWindow.argtypes = (W.HWND,)
u32.GetWindowRect.argtypes = (W.HWND, ctypes.POINTER(W.RECT))
u32.GetMessageW.argtypes = (ctypes.POINTER(W.MSG), W.HWND, W.UINT, W.UINT)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", W.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", W.HINSTANCE), ("hIcon", W.HICON), ("hCursor", W.HANDLE), ("hbrBackground", W.HBRUSH),
                ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR)]


TITLE, CLS = "ZVFIX 视觉测试窗口", "ZvfixVisualFixture"
WM_COMMAND, WM_DESTROY, WM_APP, WM_CLOSE = 0x0111, 0x0002, 0x8000, 0x0010
WS_OVERLAPPEDWINDOW, WS_VISIBLE, WS_CHILD, WS_BORDER, WS_TABSTOP = 0x00CF0000, 0x10000000, 0x40000000, 0x00800000, 0x00010000
WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x00000080
SWP_NOACTIVATE, SWP_NOZORDER = 0x0010, 0x0004
state = {"hwnd": 0, "clicks": 0, "quit": False}
cmds = []
hinst = k32.GetModuleHandleW(None)


def offscreen_xy():
    # 放到虚拟屏幕左侧之外：用户看不到，也不会遮挡任何窗口
    return u32.GetSystemMetrics(76) - 1400, u32.GetSystemMetrics(77) + 50     # SM_XVIRTUALSCREEN / SM_YVIRTUALSCREEN


def wndproc(h, msg, wp, lp):
    if msg == WM_COMMAND and (wp & 0xFFFF) == 1002:
        state["clicks"] += 1
        u32.SetWindowTextW(u32.GetDlgItem(h, 1003), f"已点击 {state['clicks']}")
        return 0
    if msg == WM_APP:
        while cmds:
            run(cmds.pop(0))
        return 0
    if msg == WM_DESTROY:
        if state.get("closing_for_reopen"):
            return 0
        u32.PostQuitMessage(0)
        return 0
    return u32.DefWindowProcW(h, msg, wp, lp)


PROC = WNDPROC(wndproc)


def create():
    x, y = offscreen_xy()
    h = u32.CreateWindowExW(WS_EX_NOACTIVATE, CLS, TITLE, WS_OVERLAPPEDWINDOW, x, y, 480, 260, None, None, hinst, None)
    child = WS_CHILD | WS_VISIBLE | WS_TABSTOP
    u32.CreateWindowExW(0, "EDIT", "", child | WS_BORDER, 20, 20, 300, 26, h, 1001, hinst, None)
    u32.CreateWindowExW(0, "BUTTON", "确定", child, 20, 60, 120, 32, h, 1002, hinst, None)
    u32.CreateWindowExW(0, "STATIC", "未点击", child, 160, 66, 200, 24, h, 1003, hinst, None)
    u32.CreateWindowExW(0, "BUTTON", "选项", child | 0x3, 20, 110, 120, 26, h, 1004, hinst, None)   # BS_AUTOCHECKBOX
    u32.ShowWindow(h, 4)                                    # SW_SHOWNOACTIVATE
    state.update(hwnd=h, clicks=0)
    return h


def info():
    return {"ok": True, "hwnd": int(state["hwnd"] or 0), "pid": k32.GetCurrentProcessId(), "title": TITLE, "class": CLS,
            "clicks": state["clicks"]}


def run(line):
    p = line.split()
    out = {"ok": True}
    h = state["hwnd"]
    if p[0] == "move":
        x, y, w, hh = map(int, p[1:5])
        if x == -1:
            x, y = offscreen_xy()
        u32.SetWindowPos(h, None, x, y, w, hh, SWP_NOACTIVATE | SWP_NOZORDER)
    elif p[0] == "shift":                                   # 相对移动（仍在虚拟屏幕之外，不激活）
        rc = W.RECT()
        u32.GetWindowRect(h, ctypes.byref(rc))
        u32.SetWindowPos(h, None, rc.left + int(p[1]), rc.top + int(p[2]), 0, 0, SWP_NOACTIVATE | SWP_NOZORDER | 0x0001)   # SWP_NOSIZE
    elif p[0] == "minimize":
        u32.ShowWindow(h, 7)                                # SW_SHOWMINNOACTIVE
    elif p[0] == "show":
        u32.ShowWindow(h, 4)                                # SW_SHOWNOACTIVATE（只用于本测试窗口自己）
    elif p[0] == "close":
        state["closing_for_reopen"] = True
        u32.DestroyWindow(h)
        state["hwnd"] = 0
    elif p[0] == "reopen":
        state["closing_for_reopen"] = True
        if h:
            u32.DestroyWindow(h)
        create()
        state["closing_for_reopen"] = False
    elif p[0] == "hang":
        k32.Sleep(int(float(p[1]) * 1000))                  # 消息循环卡住，模拟目标程序无响应
    elif p[0] == "quit":
        state["closing_for_reopen"] = False
        if h:
            u32.DestroyWindow(h)
        u32.PostQuitMessage(0)
    out.update(info())
    print(json.dumps(out, ensure_ascii=False), flush=True)


def reader(tid):
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if line == "info":
            print(json.dumps(info(), ensure_ascii=False), flush=True)
            continue
        cmds.append(line)
        if state["hwnd"]:
            u32.PostMessageW(state["hwnd"], WM_APP, 0, 0)
        else:
            u32.PostThreadMessageW(tid, WM_APP, 0, 0)
    u32.PostThreadMessageW(tid, 0x0012, 0, 0)               # 标准输入关闭（测试进程退出）→ WM_QUIT


def main():
    wc = WNDCLASSW(lpfnWndProc=PROC, hInstance=hinst, lpszClassName=CLS, hbrBackground=6)   # COLOR_WINDOW+1
    u32.RegisterClassW(ctypes.byref(wc))
    create()
    print(json.dumps(info(), ensure_ascii=False), flush=True)
    tid = k32.GetCurrentThreadId()
    threading.Thread(target=reader, args=(tid,), daemon=True).start()
    msg = W.MSG()
    while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if not msg.hWnd and msg.message == WM_APP:
            while cmds:
                run(cmds.pop(0))
            continue
        u32.TranslateMessage(ctypes.byref(msg))
        u32.DispatchMessageW(ctypes.byref(msg))


if __name__ == "__main__":
    main()
