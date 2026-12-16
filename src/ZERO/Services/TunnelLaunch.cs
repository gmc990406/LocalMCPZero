using System;

namespace ZERO.Services;

/// <summary>
/// 隧道启动参数。quick 是免账号随机隧道；named 是 Cloudflare 命名隧道；
/// tailscale 把本机端口交给已登录的 Tailscale Funnel。
/// </summary>
public sealed class TunnelLaunch
{
    public string Kind { get; }
    public bool Named => Kind == "named";
    public bool IsTailscale => Kind == "tailscale";
    public string Arguments { get; }
    /// <summary>Cloudflare 命名隧道令牌。通过环境变量交给 cloudflared，不放进命令行。</summary>
    public string Token { get; }
    /// <summary>固定公网源。随机隧道和 Tailscale 要等日志里出现地址。</summary>
    public string? PublicOrigin { get; }

    TunnelLaunch(string kind, string arguments, string token, string? publicOrigin)
    {
        Kind = kind;
        Arguments = arguments;
        Token = token;
        PublicOrigin = publicOrigin;
    }

    public static TunnelLaunch Quick(int port) =>
        new("quick", $"tunnel --no-autoupdate --url http://127.0.0.1:{port}", "", null);

    public static TunnelLaunch Tailscale(int port) =>
        new("tailscale", $"funnel --yes http://127.0.0.1:{port}", "", null);

    public static bool TryNamed(string host, string token, out TunnelLaunch plan, out string error)
    {
        plan = Quick(0);
        if (!TryNormalizeHost(host, out var origin, out error)) return false;
        token = (token ?? "").Trim();
        if (token.Length < 20 || token.Contains(' ') || token.Contains('\n') || token.Contains('\r') || token.Contains('\t'))
        {
            error = "请粘贴 Cloudflare 隧道令牌";
            return false;
        }
        plan = new TunnelLaunch("named", "tunnel --no-autoupdate run", token, origin);
        error = "";
        return true;
    }

    public static bool TryNormalizeHost(string raw, out string origin, out string error)
    {
        origin = "";
        raw = (raw ?? "").Trim();
        if (raw.Length == 0)
        {
            error = "请填写固定隧道的主机名，例如 mcp.example.com";
            return false;
        }
        if (!raw.Contains("://", StringComparison.Ordinal)) raw = "https://" + raw;
        if (!Uri.TryCreate(raw, UriKind.Absolute, out var uri) || !string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase))
        {
            error = "主机名需要是 https 地址，例如 https://mcp.example.com";
            return false;
        }
        if (!string.IsNullOrEmpty(uri.UserInfo) || (uri.PathAndQuery != "/" && uri.PathAndQuery.Length > 0) || !string.IsNullOrEmpty(uri.Fragment))
        {
            error = "主机名不要带路径或参数";
            return false;
        }
        if (uri.Host.EndsWith("trycloudflare.com", StringComparison.OrdinalIgnoreCase))
        {
            error = "trycloudflare.com 是随机隧道地址。固定隧道请填你自己的域名";
            return false;
        }
        if (uri.Host.Length == 0 || !uri.Host.Contains('.'))
        {
            error = "主机名需要是完整域名，例如 mcp.example.com";
            return false;
        }
        origin = uri.GetLeftPart(UriPartial.Authority).TrimEnd('/');
        error = "";
        return true;
    }

    /// <summary>cloudflared 连上命名隧道时会打出这一行。</summary>
    public static bool IsConnected(string line) =>
        line.Contains("Registered tunnel connection", StringComparison.OrdinalIgnoreCase);
}
