using System;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace ZERO.Services;

/// <summary>解析 tailscale status、登录地址和 Funnel 公网地址。不启动进程。</summary>
public static class TailscaleLaunch
{
    public const string MsiName = "tailscale-setup-1.106.6-amd64.msi";

    static readonly Regex LoginUrlRx = new(@"https://login\.tailscale\.com/[A-Za-z0-9_./?=&%-]+", RegexOptions.IgnoreCase);
    static readonly Regex OriginRx = new(@"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net", RegexOptions.IgnoreCase);

    public readonly struct State
    {
        public State(string backend, bool loggedIn, string? dnsName, string? authUrl)
        {
            Backend = backend;
            LoggedIn = loggedIn;
            DnsName = dnsName;
            AuthUrl = string.IsNullOrWhiteSpace(authUrl) ? null : authUrl;
        }

        public string Backend { get; }
        public bool LoggedIn { get; }
        public string? DnsName { get; }
        public string? AuthUrl { get; }
    }

    public static bool TryParseStatus(string json, out State state)
    {
        state = new State("", false, null, null);
        if (string.IsNullOrWhiteSpace(json)) return false;
        try
        {
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            string backend = root.TryGetProperty("BackendState", out var b) ? b.GetString() ?? "" : "";
            string? dns = null;
            if (root.TryGetProperty("Self", out var self) && self.ValueKind == JsonValueKind.Object
                && self.TryGetProperty("DNSName", out var d))
                dns = d.GetString()?.Trim().TrimEnd('.');
            string? auth = root.TryGetProperty("AuthURL", out var a) ? a.GetString() : null;
            bool loggedIn = string.Equals(backend, "Running", StringComparison.OrdinalIgnoreCase);
            state = new State(backend, loggedIn, string.IsNullOrWhiteSpace(dns) ? null : dns, auth);
            return backend.Length > 0;
        }
        catch (JsonException) { return false; }
    }

    public static bool IsAuthKey(string value)
    {
        value = (value ?? "").Trim();
        if (value.Length < 20 || !value.StartsWith("tskey-auth-", StringComparison.Ordinal)) return false;
        return value.IndexOfAny(new[] { ' ', '\t', '\r', '\n' }) < 0;
    }

    public static string? MatchLoginUrl(string line)
    {
        var m = LoginUrlRx.Match(line ?? "");
        return m.Success ? m.Value.TrimEnd('.', ',', ';') : null;
    }

    public static string? MatchPublicOrigin(string line)
    {
        var m = OriginRx.Match(line ?? "");
        return m.Success ? m.Value : null;
    }
}
