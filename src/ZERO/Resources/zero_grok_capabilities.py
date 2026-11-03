"""Read-only Grok capability observations; never include private config values."""
from __future__ import annotations
import json
import re
import subprocess
import time
from pathlib import Path

_TOOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]{0,79}$")
# Discovery tools can call anything, so a whitelist must not hand them to the executor.
_HIDDEN_IN_WHITELIST = frozenset({"search_tool", "use_tool"})
# Dispatcher spellings that are not the grok built-in name. Targets are tried in order;
# a target that is not in the observed catalog does not match (fail-closed).
_TOOL_ALIASES = {
    "bash": ("run_terminal_command",),
    "shell": ("run_terminal_command",),
    "terminal": ("run_terminal_command",),
    "run_command": ("run_terminal_command",),
    "execute_command": ("run_terminal_command",),
    "exec": ("run_terminal_command",),
    "exec_command": ("run_terminal_command",),
    "powershell": ("run_terminal_command",),
    "pwsh": ("run_terminal_command",),
    "cmd": ("run_terminal_command",),
    "read": ("read_file",),
    "readfile": ("read_file",),
    "cat": ("read_file",),
    "edit": ("search_replace",),
    "edit_file": ("search_replace",),
    "str_replace": ("search_replace",),
    "strreplace": ("search_replace",),
    "search_and_replace": ("search_replace",),
    "replace": ("search_replace",),
    "ls": ("list_dir",),
    "list": ("list_dir",),
    "listdir": ("list_dir",),
    "list_directory": ("list_dir",),
    "dir": ("list_dir",),
    "rg": ("grep",),
    "ripgrep": ("grep",),
    "websearch": ("web_search",),
    "web_search_tool": ("web_search",),
    "webfetch": ("web_fetch", "open_page"),
    "fetch": ("web_fetch", "open_page"),
    "browse": ("open_page", "web_fetch"),
    "openpage": ("open_page",),
    "browse_page": ("open_page",),
    "write_file": ("write",),
    "writefile": ("write",),
    "create_file": ("write",),
    "searchtool": ("search_tool",),
    "mcp_search": ("search_tool",),
    "usetool": ("use_tool",),
    "mcp_call": ("use_tool",),
    "todo": ("todo_write",),
    "todowrite": ("todo_write",),
}


class ToolNameUnknown(ValueError):
    """Requested names that do not map onto the observed grok built-in catalog."""

    def __init__(self, unknown, available):
        self.unknown = [str(item) for item in unknown]
        self.available = [str(item) for item in available]
        super().__init__(
            "TOOL_NAME_UNKNOWN: unknown=" + ",".join(self.unknown)
            + "; available=" + ",".join(self.available)
        )


def canonical_tool_name(name: str, catalog_names):
    """Map one dispatcher spelling onto a catalog name. None when nothing in the catalog matches."""
    if not isinstance(name, str) or not name:
        return None
    names = [item for item in catalog_names if isinstance(item, str) and item]
    folded = {}
    for item in names:
        folded.setdefault(item.casefold(), item)
    if name in names:
        return name
    hit = folded.get(name.casefold())
    if hit:
        return hit
    hyphen = name.replace("-", "_")
    if hyphen != name:
        if hyphen in names:
            return hyphen
        hit = folded.get(hyphen.casefold())
        if hit:
            return hit
    keys = [name.casefold()]
    if hyphen.casefold() not in keys:
        keys.append(hyphen.casefold())
    for key in keys:
        for target in _TOOL_ALIASES.get(key, ()):
            if target in names:
                return target
            hit = folded.get(target.casefold())
            if hit:
                return hit
    return None


def executor_visible_tools(names):
    """Canonical whitelist the executor may see, sorted. Drops search_tool and use_tool."""
    visible = []
    seen = set()
    for name in names or []:
        if not isinstance(name, str) or name in _HIDDEN_IN_WHITELIST or name in seen:
            continue
        seen.add(name)
        visible.append(name)
    return sorted(visible)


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
    names = catalog["names"]
    if tools:
        if not cli.get("supports_tool_filter"):
            raise ValueError("TOOL_FILTER_UNAVAILABLE: Grok CLI 不支持 --tools")
        if not names:
            raise ValueError("TOOL_CATALOG_MISSING: 无已观测到的工具名称")
        mapped = []
        unknown = []
        for item in tools:
            canon = canonical_tool_name(item, names)
            if not canon:
                unknown.append(item)
                continue
            if canon not in mapped:
                mapped.append(canon)
        if unknown:
            raise ToolNameUnknown(unknown, sorted(str(item) for item in names if isinstance(item, str)))
        tools = mapped
    # A restricted task must retain a way to hand back its authenticated result.
    # Checked before discovery tools are removed, so use_tool still counts as a route here.
    report_routes = {"run_terminal_command", "use_tool"} & set(names)
    if tools and report_routes and not (set(tools) & report_routes):
        raise ValueError("TOOL_REPORT_ROUTE_MISSING: 至少保留一个有效的任务结果回传工具")
    if tools:
        # Whitelist mode must not expose MCP discovery. An empty remainder would drop
        # --tools entirely and show every tool, so that case stays closed.
        visible = [item for item in tools if item not in _HIDDEN_IN_WHITELIST]
        if not visible:
            raise ValueError("TOOL_REPORT_ROUTE_MISSING: 白名单模式下不向执行方暴露 search_tool 和 use_tool，请另选至少一个内置工具")
        tools = visible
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
