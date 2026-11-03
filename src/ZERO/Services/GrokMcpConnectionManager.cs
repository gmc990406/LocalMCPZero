using System;
using System.IO;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace ZERO.Services;

/// <summary>
/// 用户级 Grok 配置里只维护名为 zero 的 MCP。
/// 同一台电脑用当前 ZERO 实例的回环地址，不把临时隧道当成唯一地址。
/// 不改其他 MCP 项，不结束无关的 Grok 进程，日志里不写令牌和完整地址。
/// </summary>
public static class GrokMcpConnectionManager
{
    static readonly SemaphoreSlim Gate = new(1, 1);
    static readonly HttpClient Http = new(new HttpClientHandler { UseProxy = false })
    {
        Timeout = TimeSpan.FromSeconds(8),
    };

    public static event Action? Changed;

    public static string StateText { get; private set; } = "未检查";
    public static string DetailText { get; private set; } = "";

    public static string ConfigPath() =>
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".grok", "config.toml");

    public static string ExpectedUrl(int port, string token) =>
        "http://127.0.0.1:" + port.ToString() + "/" + (token ?? "") + "/mcp";

    public static async Task CheckAsync(int port, string token)
    {
        if (port <= 0 || string.IsNullOrWhiteSpace(token))
        {
            Set("修复失败", "当前实例没有可用的端口");
            return;
        }
        if (!await Gate.WaitAsync(5000).ConfigureAwait(false))
        {
            Set("修复失败", "已有自检在进行");
            return;
        }
        try
        {
            Set("检查中", "正在核对用户级 zero");
            string expected = ExpectedUrl(port, token);
            Set("修复中", "正在核对 Grok 实际配置与本实例回环");
            string error = Repair(ConfigPath(), expected);
            if (error.Length > 0)
            {
                Set("修复失败", error);
                return;
            }
            await Task.Delay(200).ConfigureAwait(false);
            if (await ProbeAsync(expected).ConfigureAwait(false))
                Set("配置已核对", "Grok 配置及回环工具可用；执行方交回由实际任务验证，本地结果助手可独立回传");
            else
                Set("修复失败", "改完后仍读不到进度和交回工具。请在 Grok 里重新打开，或手动检查用户级 zero。不要另建一个 MCP 名。");
        }
        catch (Exception)
        {
            Set("修复失败", "自检失败。请查看 ZERO 是否在监听，并确认用户级 MCP 名是 zero。");
        }
        finally
        {
            Gate.Release();
        }
    }

    /// <summary>只替换 [mcp_servers.zero] 的 url。成功返回空字符串。失败时用备份还原。</summary>
    public static string Repair(string path, string expectedUrl)
    {
        if (string.IsNullOrWhiteSpace(expectedUrl) || !expectedUrl.StartsWith("http://127.0.0.1:", StringComparison.Ordinal))
            return "只接受本机回环地址";
        try
        {
            string text = File.Exists(path) ? File.ReadAllText(path, Encoding.UTF8) : "";
            string updated = ReplaceZeroUrl(text, expectedUrl, out bool changed);
            if (!changed)
                return "";
            string? dir = Path.GetDirectoryName(path);
            if (!string.IsNullOrEmpty(dir))
                Directory.CreateDirectory(dir);
            if (File.Exists(path))
                Backup(path);
            string tmp = path + ".tmp";
            File.WriteAllText(tmp, updated, new UTF8Encoding(false));
            if (File.Exists(path))
                File.Replace(tmp, path, null);
            else
                File.Move(tmp, path);
            return "";
        }
        catch (Exception)
        {
            return "写入用户级配置失败，原文件已按备份保留";
        }
    }

    public static string ReplaceZeroUrl(string text, string expectedUrl, out bool changed)
    {
        text ??= "";
        string quoted = "\"" + expectedUrl.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"";
        string line = "url = " + quoted;
        var head = new Regex(@"(?m)^[ \t]*\[mcp_servers\.zero\][ \t]*(?:#.*)?\r?$");
        Match match = head.Match(text);
        if (!match.Success)
        {
            string body = text.Length > 0 && !text.EndsWith("\n", StringComparison.Ordinal) ? text + "\n" : text;
            changed = true;
            return body + "\n[mcp_servers.zero]\n" + line + "\nenabled = true\n";
        }
        int next = NextHeader(text, match.Index + match.Length);
        string block = text.Substring(match.Index, next - match.Index);
        var urlLine = new Regex(@"(?m)^[ \t]*url[ \t]*=[ \t]*(['""])(.*?)\1[ \t]*(?:#.*)?\r?$");
        Match found = urlLine.Match(block);
        if (found.Success)
            block = string.Concat(block.AsSpan(0, found.Index), line, block.AsSpan(found.Index + found.Length));
        else
        {
            if (!block.EndsWith("\n", StringComparison.Ordinal))
                block += "\n";
            block += line + "\n";
        }
        var enabledLine = new Regex(@"(?m)^[ \t]*enabled[ \t]*=[ \t]*(true|false)[ \t]*(?:#.*)?\r?$");
        if (enabledLine.IsMatch(block))
            block = enabledLine.Replace(block, "enabled = true", 1);
        else
            block += (block.EndsWith("\n", StringComparison.Ordinal) ? "" : "\n") + "enabled = true\n";
        string updated = text.Substring(0, match.Index) + block + text.Substring(next);
        changed = updated != text;
        return updated;
    }

    static int NextHeader(string text, int from)
    {
        var rx = new Regex(@"(?m)^[ \t]*\[");
        Match m = rx.Match(text, from);
        return m.Success ? m.Index : text.Length;
    }

    static void Backup(string path)
    {
        string root = Path.Combine(Environment.GetEnvironmentVariable("ZERO_DATA_ROOT") ?? Path.Combine(AppContext.BaseDirectory, "ZERO-Data"), "backups");
        Directory.CreateDirectory(root);
        string stamp = DateTime.Now.ToString("yyyyMMdd-HHmmss-fff");
        string dest = Path.Combine(root, "grok-config-" + stamp + ".toml");
        File.Copy(path, dest, false);
        byte[] bytes = File.ReadAllBytes(path);
        string hash = Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant();
        File.WriteAllText(dest + ".sha256", hash + "\n", new UTF8Encoding(false));
        File.SetAttributes(dest, File.GetAttributes(dest) | FileAttributes.ReadOnly);
    }

    static async Task<bool> ProbeAsync(string url)
    {
        try
        {
            using var first = await SendAsync(url, "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":\"2025-03-26\",\"capabilities\":{},\"clientInfo\":{\"name\":\"zero-heal\",\"version\":\"1\"}}}", "").ConfigureAwait(false);
            if (first == null || !first.IsSuccessStatusCode)
            {
                first?.Dispose();
                return false;
            }
            string session = "";
            if (first.Headers.TryGetValues("Mcp-Session-Id", out var values))
            {
                foreach (string value in values)
                {
                    session = value;
                    break;
                }
            }
            first.Dispose();
            try
            {
                using var note = await SendAsync(url, "{\"jsonrpc\":\"2.0\",\"method\":\"notifications/initialized\"}", session).ConfigureAwait(false);
            }
            catch (Exception) { }
            using var second = await SendAsync(url, "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/list\",\"params\":{}}", session).ConfigureAwait(false);
            if (second == null || !second.IsSuccessStatusCode)
                return false;
            string body = await second.Content.ReadAsStringAsync().ConfigureAwait(false);
            foreach (string candidate in body.StartsWith("{", StringComparison.Ordinal)
                ? new[] { body } : body.Split('\n'))
            {
                string json = candidate.StartsWith("data:", StringComparison.Ordinal) ? candidate.Substring(5).Trim() : candidate.Trim();
                if (!json.StartsWith("{", StringComparison.Ordinal)) continue;
                using var doc = JsonDocument.Parse(json);
                if (!doc.RootElement.TryGetProperty("result", out var result)
                    || !result.TryGetProperty("tools", out var tools) || tools.ValueKind != JsonValueKind.Array) continue;
                bool progress = false, submit = false;
                foreach (var tool in tools.EnumerateArray())
                {
                    if (!tool.TryGetProperty("name", out var name)) continue;
                    progress |= name.GetString() == "liantiao_progress";
                    submit |= name.GetString() == "liantiao_submit";
                }
                if (progress && submit) return true;
            }
            return false;
        }
        catch (Exception)
        {
            return false;
        }
    }

    static async Task<HttpResponseMessage?> SendAsync(string url, string json, string session)
    {
        using var req = new HttpRequestMessage(HttpMethod.Post, url);
        req.Headers.TryAddWithoutValidation("Accept", "application/json, text/event-stream");
        if (session.Length > 0)
            req.Headers.TryAddWithoutValidation("Mcp-Session-Id", session);
        req.Content = new StringContent(json, Encoding.UTF8, "application/json");
        return await Http.SendAsync(req).ConfigureAwait(false);
    }

    static void Set(string state, string detail)
    {
        StateText = state;
        DetailText = detail ?? "";
        try { AppLog.Write("联调", "Grok zero MCP：" + StateText + "。" + DetailText); }
        catch (Exception) { }
        try { Changed?.Invoke(); }
        catch (Exception) { }
    }
}
