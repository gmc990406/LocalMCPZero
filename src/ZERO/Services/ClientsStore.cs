using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using Microsoft.Data.Sqlite;

namespace ZERO.Services;

/// <summary>侧栏「已接入」读取治理库 mcp_clients / mcp_client_calls。只含名称、版本、工具名和时间。</summary>
public sealed record McpClientRow(
    string Key,
    string Name,
    string Version,
    string Kind,
    string Access,
    DateTime FirstSeen,
    DateTime LastSeen,
    int Calls,
    string Status,
    bool InSession);

public sealed record McpCallRow(string Tool, DateTime At);

public static class ClientsStore
{
    const int RefreshMin = 10;
    const int RefreshMax = 604800;

    public static int AutoRefreshSeconds()
    {
        int value = GovernanceStore.GetInt("clients.auto_refresh_seconds");
        return value >= RefreshMin && value <= RefreshMax ? value : 0;
    }

    /// <summary>0 关闭。正数必须 ≥ 10，由界面在用户点「确认」之后调用。</summary>
    public static void SetAutoRefreshSeconds(int seconds)
    {
        int value = seconds <= 0 ? 0 : seconds;
        if (value != 0 && (value < RefreshMin || value > RefreshMax))
            throw new ArgumentOutOfRangeException(nameof(seconds));
        GovernanceStore.Set("clients.auto_refresh_seconds", value.ToString(CultureInfo.InvariantCulture));
    }

    public static IReadOnlyList<McpClientRow> List()
    {
        var rows = new List<McpClientRow>();
        int minutes = OnlineMinutes();
        double now = Now();
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText =
            "SELECT c.key, c.name, c.version, c.kind, c.access, c.first_seen, c.last_seen, c.calls, c.last_state, " +
            "CASE WHEN EXISTS (SELECT 1 FROM liantiao_sessions s WHERE s.dispatcher_key=c.key AND s.state IN ('awaiting_bind','awaiting_confirm','checking','active')) " +
            "OR EXISTS (SELECT 1 FROM liantiao_parties p JOIN liantiao_sessions s2 ON s2.id=p.session_id WHERE p.dispatcher_key=c.key AND s2.state IN ('awaiting_bind','awaiting_confirm','checking','active')) " +
            "OR EXISTS (SELECT 1 FROM liantiao_tasks t WHERE t.state='running' AND (t.dispatcher_key=c.key OR t.executor=c.key)) " +
            "THEN 1 ELSE 0 END " +
            "FROM mcp_clients c ORDER BY c.last_seen DESC";
        using var r = cmd.ExecuteReader();
        while (r.Read())
        {
            double seen = r.GetDouble(6);
            string stored = r.IsDBNull(8) ? "" : r.GetString(8);
            rows.Add(new McpClientRow(
                r.GetString(0),
                r.IsDBNull(1) ? "" : r.GetString(1),
                r.IsDBNull(2) ? "" : r.GetString(2),
                r.IsDBNull(3) ? "" : r.GetString(3),
                r.IsDBNull(4) ? "" : r.GetString(4),
                MemoryStore.ToLocal(r.GetDouble(5)),
                MemoryStore.ToLocal(seen),
                r.IsDBNull(7) ? 0 : (int)r.GetInt64(7),
                StatusLabel(seen, stored, minutes, now),
                !r.IsDBNull(9) && r.GetInt64(9) != 0));
        }
        return rows;
    }

    public static IReadOnlyList<McpCallRow> RecentCalls(string key, int limit = 20)
    {
        var rows = new List<McpCallRow>();
        if (string.IsNullOrWhiteSpace(key)) return rows;
        int n = limit < 1 ? 1 : Math.Min(limit, 20);
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT tool, ts FROM mcp_client_calls WHERE client_key=$k ORDER BY ts DESC, id DESC LIMIT $n";
        cmd.Parameters.AddWithValue("$k", key);
        cmd.Parameters.AddWithValue("$n", n);
        using var r = cmd.ExecuteReader();
        while (r.Read())
        {
            string tool = r.IsDBNull(0) ? "" : r.GetString(0);
            if (tool.Length == 0) continue;
            rows.Add(new McpCallRow(tool, MemoryStore.ToLocal(r.GetDouble(1))));
        }
        return rows;
    }

    /// <summary>与 zero_clients.status_label 同一套：≤N 在线，超出空闲，超过 N×6 或已确认断开为断开。</summary>
    public static string StatusLabel(double lastSeen, string stored, int onlineMinutes, double now)
    {
        int minutes = onlineMinutes > 0 && onlineMinutes <= 10080 ? onlineMinutes : 5;
        double window = minutes * 60.0;
        double age = now - lastSeen;
        if (stored == "断开" && age <= window * 6) return "断开";
        if (age <= window) return "在线";
        if (age <= window * 6) return "空闲";
        return "断开";
    }

    static int OnlineMinutes()
    {
        int value = GovernanceStore.GetInt("clients.online_minutes");
        return value > 0 && value <= 10080 ? value : 5;
    }

    static double Now() => DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;

    static SqliteConnection Open()
    {
        string path = GovernanceStore.DbPath;
        string? dir = Path.GetDirectoryName(Path.GetFullPath(path));
        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
        var c = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = path, Mode = SqliteOpenMode.ReadWriteCreate, Pooling = false, DefaultTimeout = 10,
        }.ToString());
        c.Open();
        try
        {
            using var cmd = c.CreateCommand();
            cmd.CommandText = "PRAGMA busy_timeout=10000;";
            cmd.ExecuteNonQuery();
            SchemaMigrator.Migrate(c, path, "governance");
            return c;
        }
        catch
        {
            c.Dispose();
            throw;
        }
    }
}
