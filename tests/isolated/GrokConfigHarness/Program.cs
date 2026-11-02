using System;
using System.Text.RegularExpressions;
using ZERO.Services;

internal static class Program
{
    static int Main()
    {
        string expected = "http://127.0.0.1:18799/test-only/mcp";
        string[] inputs = {
            "",
            "[mcp_servers.zero]\nurl = \"old\"\nenabled = false\n",
            "[mcp_servers.zero]\r\nurl = \"old\"\r\nenabled = false\r\n",
            "[mcp_servers.zero] # keep section\n  url = 'old' # old endpoint\n enabled = false # disabled\n",
            "[mcp_servers.other]\nurl = \"keep-other\"\n\n[mcp_servers.zero]\nurl=\"old\"\n\n[models]\ndefault=\"keep-model\"\n",
            "[mcp_servers.zero]\nurl = \"" + expected + "\"\nenabled = true\n",
        };
        foreach (string input in inputs)
        {
            string result = GrokMcpConnectionManager.ReplaceZeroUrl(input, expected, out bool changed);
            if (!result.Contains(expected) || !result.Contains("enabled = true") || changed != (input != result))
                throw new Exception("Normalization failed");
            if (result.Contains("old") || Regex.Matches(result, Regex.Escape(expected)).Count != 1)
                throw new Exception("Duplicate or stale endpoint");
            if (input.Contains("keep-other") && (!result.Contains("keep-other") || !result.Contains("keep-model")))
                throw new Exception("Unrelated settings changed");
            string twice = GrokMcpConnectionManager.ReplaceZeroUrl(result, expected, out bool secondChanged);
            if (secondChanged || twice != result) throw new Exception("Not idempotent");
        }
        Console.WriteLine("PASS: 6 Grok config normalization cases (LF, CRLF, comments, disabled, other sections, idempotency)");
        return 0;
    }
}

namespace ZERO.Services
{
    public static class AppLog
    {
        public static void Write(string category, string message) { }
    }
}
