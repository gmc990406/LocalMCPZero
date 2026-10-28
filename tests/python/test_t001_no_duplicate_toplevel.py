"""T001：AST 检查 —— 服务脚本中不得有重复的顶层函数/类名（F01：两个 _capture 互相覆盖导致截图永远失败）"""
import ast
import collections

import pytest
import zvfix_env as Z

FILES = ["server.py", "zero_ui.py", "zero_gov.py"]


@pytest.mark.parametrize("name", FILES)
def test_no_duplicate_toplevel_names(name):
    tree = ast.parse((Z.RESOURCES / name).read_text(encoding="utf-8"), filename=name)
    names = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    dup = {k: v for k, v in collections.Counter(names).items() if v > 1}
    assert not dup, f"{name} 存在重复的顶层定义：{dup}"


def test_capture_functions_are_distinct():
    src = (Z.RESOURCES / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    names = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert "_capture_screen" in names and "_capture_http_response" in names
    assert "_capture" not in names, "旧的同名 _capture 不应再存在"
