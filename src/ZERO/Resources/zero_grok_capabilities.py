"""Read-only Grok capability observations; never include private config values."""
from __future__ import annotations
import json
import re
import subprocess
import time
from pathlib import Path

_TOOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]{0,79}$")


def selected_tools(value):
    if not value:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError) as e:
            raise ValueError("tools_json 必须是 JSON 数组") from e
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("tools_json 必须是最多32项的 JSON 数组")
    found = []
    for item in value:
        if not isinstance(item, str) or not _TOOL_RE.fullmatch(item):
            raise ValueError("tools_json 含无效工具名称")
        if item not in found:
            found.append(item)
    return found


def observed_catalog(log_dir: Path):
    """Recent execution log only. This is NOT a live exhaustive tool registry."""
    try:
        files = sorted(log_dir.glob("T-*.out"), key=lambda x: x.stat().st_mtime, reverse=True)[:16]
    except OSError:
        files = []
    for f in files:
        try:
            with f.open("rb") as h:
                size = f.stat().st_size
                if size > 750000:
                    h.seek(size - 750000)
                lines = h.read().decode("utf-8", "replace").splitlines()
            for line in reversed(lines):
                if not line.startswith("{") or '"available_commands"' not in line:
                    continue
                data = json.loads(line)
                if data.get("type") != "available_commands":
                    continue
                items = data.get("tools", [])
                names = sorted({x for x in items if isinstance(x, str) and _TOOL_RE.fullmatch(x)})
                if names:
                    return {"names": names[:200], "source": f.name, "observed_at": int(f.stat().st_mtime)}
        except (ValueError, TypeError, OSError):
            continue
    return {"names": [], "source": "", "observed_at": None}


def cli_info(exe: str):
    """Introspects CLI without requesting a model turn. Never surface inspect config values."""
    def run(*args):
        try:
            p = subprocess.run([exe, *args], capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
            return p.stdout.decode("utf-8", "replace")[:262144] if p.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""
    if not exe or not Path(exe).is_file():
        return {"version": "", "supports_tool_filter": False, "mcp_server_names": []}
    help_text = run("--help")
    names = []
    try:
        data = json.loads(run("inspect", "--json"))
        for item in data.get("mcpServers", []):
            name = str(item.get("name") or "") if isinstance(item, dict) else ""
            if _TOOL_RE.fullmatch(name):
                names.append(name)
    except (TypeError, ValueError):
        pass
    return {"version": run("--version").strip()[:120], "supports_tool_filter": "--tools" in help_text,
            "mcp_server_names": sorted(set(names))[:64]}


def check_tool_request(value, catalog, cli):
    tools = selected_tools(value)
    if tools:
        if not cli.get("supports_tool_filter"):
            raise ValueError("TOOL_FILTER_UNAVAILABLE: Grok CLI 不支持 --tools")
        if not catalog["names"]:
            raise ValueError("TOOL_CATALOG_MISSING: 无已观测到的工具名称")
        unknown = [t for t in tools if t not in catalog["names"]]
        if unknown:
            raise ValueError("TOOL_NOT_OBSERVED: " + ",".join(unknown[:8]))
    # A restricted task must retain a way to hand back its authenticated result.
    report_routes = {"run_terminal_command", "use_tool"} & set(catalog["names"])
    if tools and report_routes and not (set(tools) & report_routes):
        raise ValueError("TOOL_REPORT_ROUTE_MISSING: 至少保留一个有效的任务结果回传工具")
    return json.dumps(tools, ensure_ascii=False)


def snapshot(exe: str, log_dir: Path, detail: bool = False):
    catalog = observed_catalog(log_dir)
    cli = cli_info(exe)
    out = {
        "cli_version": cli["version"],
        "supports_tool_filter": cli["supports_tool_filter"],
        "mcp_server_names": cli["mcp_server_names"],
        "observed_tool_count": len(catalog["names"]),
        "observed_at": catalog["observed_at"],
        "observed_source": catalog["source"],
        "inventory_is_live": False,
        "selection_scope": "grok_builtin_tools_only",
        "native_compact_headless_verified": False,
    }
    if detail:
        out["observed_tools"] = catalog["names"]
    return out
