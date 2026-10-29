using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Data.Sqlite;

namespace ZERO.Services;

/// <summary>联调设置与门禁口令的界面侧读写。策略键走 GovernanceStore.Get/Set；口令表只存盐和哈希，明文只出现在返回值里。</summary>
public sealed record LiantiaoSettings(
    bool Enabled,
    string Dispatcher,
    string Executor,
    int MaxParallel,
    int SessionMinutes,
    int PasscodeMinutes,
    string Workroot,
    string GrokExe,
    string Proxy,
    int OnlineMinutes,
    int AutoRefreshSeconds);

public static class LiantiaoStore
{
    const int ParallelLo = 1, ParallelHi = 8;
    const int SessionLo = 10, SessionHi = 720;
    const int PassLo = 1, PassHi = 10080;
    const int OnlineLo = 1, OnlineHi = 10080;
    const int RefreshLo = 0, RefreshHi = 604800;

    public static LiantiaoSettings Settings() => new(
        GovernanceStore.GetBool("liantiao.enabled"),
        ReadText("liantiao.dispatcher", "grok_bot", false),
        ReadText("liantiao.executor", "grok_build", false),
        ReadInt("liantiao.max_parallel", ParallelLo, ParallelHi, 2),
        ReadInt("liantiao.session_minutes", SessionLo, SessionHi, 120),
        ReadInt("liantiao.passcode_minutes", PassLo, PassHi, 10),
        ReadText("liantiao.workroot", "", true),
        ReadText("liantiao.grok_exe", @"C:\Users\Administrator\.grok\bin\grok.exe", false),
        ReadText("liantiao.proxy", "http://127.0.0.1:7890", false),
        ReadInt("clients.online_minutes", OnlineLo, OnlineHi, 5),
        ReadInt("clients.auto_refresh_seconds", RefreshLo, RefreshHi, 0));

    /// <summary>把同一组策略写回治理库。越界数字和空白的必填项先回落到默认值。</summary>
    public static void Save(LiantiaoSettings value)
    {
        var s = Clamp(value);
        GovernanceStore.Set("liantiao.enabled", s.Enabled ? "1" : "0");
        GovernanceStore.Set("liantiao.dispatcher", s.Dispatcher);
        GovernanceStore.Set("liantiao.executor", s.Executor);
        GovernanceStore.Set("liantiao.max_parallel", s.MaxParallel.ToString(CultureInfo.InvariantCulture));
        GovernanceStore.Set("liantiao.session_minutes", s.SessionMinutes.ToString(CultureInfo.InvariantCulture));
        GovernanceStore.Set("liantiao.passcode_minutes", s.PasscodeMinutes.ToString(CultureInfo.InvariantCulture));
        GovernanceStore.Set("liantiao.workroot", s.Workroot);
        GovernanceStore.Set("liantiao.grok_exe", s.GrokExe);
        GovernanceStore.Set("liantiao.proxy", s.Proxy);
        GovernanceStore.Set("clients.online_minutes", s.OnlineMinutes.ToString(CultureInfo.InvariantCulture));
        GovernanceStore.Set("clients.auto_refresh_seconds", s.AutoRefreshSeconds.ToString(CultureInfo.InvariantCulture));
    }

    /// <summary>生成 6 位口令并作废尚未使用的旧口令。明文只返回给界面，不写日志、不写文件。</summary>
    public static (string code, DateTime expires) NewPasscode()
    {
        int minutes = Settings().PasscodeMinutes;
        double now = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;
        double exp = now + minutes * 60.0;
        string code = RandomNumberGenerator.GetInt32(0, 1_000_000).ToString("D6", CultureInfo.InvariantCulture);
        string saltHex = Hex(RandomNumberGenerator.GetBytes(16));
        string hash = Hash(saltHex, code);
        using var c = Open();
        using var tx = c.BeginTransaction();
        try
        {
            Exec(c, tx, "UPDATE liantiao_passcodes SET used_at=$n, used_by='superseded' WHERE used_at IS NULL", ("$n", now));
            Exec(c, tx,
                "INSERT INTO liantiao_passcodes(salt, hash, created_at, expires_at, attempts) VALUES($s,$h,$c,$e,0)",
                ("$s", saltHex), ("$h", hash), ("$c", now), ("$e", exp));
            tx.Commit();
        }
        catch
        {
            try { tx.Rollback(); } catch (SqliteException) { }
            throw;
        }
        return (code, MemoryStore.ToLocal(exp));
    }

    static LiantiaoSettings Clamp(LiantiaoSettings s) => new(
        s.Enabled,
        string.IsNullOrWhiteSpace(s.Dispatcher) ? FallbackText("liantiao.dispatcher", "grok_bot", false) : s.Dispatcher.Trim(),
        string.IsNullOrWhiteSpace(s.Executor) ? FallbackText("liantiao.executor", "grok_build", false) : s.Executor.Trim(),
        ClampInt(s.MaxParallel, ParallelLo, ParallelHi, "liantiao.max_parallel", 2),
        ClampInt(s.SessionMinutes, SessionLo, SessionHi, "liantiao.session_minutes", 120),
        ClampInt(s.PasscodeMinutes, PassLo, PassHi, "liantiao.passcode_minutes", 10),
        string.IsNullOrWhiteSpace(s.Workroot) ? "" : s.Workroot.Trim(),
        string.IsNullOrWhiteSpace(s.GrokExe) ? FallbackText("liantiao.grok_exe", @"C:\Users\Administrator\.grok\bin\grok.exe", false) : s.GrokExe.Trim(),
        string.IsNullOrWhiteSpace(s.Proxy) ? FallbackText("liantiao.proxy", "http://127.0.0.1:7890", false) : s.Proxy.Trim(),
        ClampInt(s.OnlineMinutes, OnlineLo, OnlineHi, "clients.online_minutes", 5),
        ClampInt(s.AutoRefreshSeconds, RefreshLo, RefreshHi, "clients.auto_refresh_seconds", 0));

    static int ClampInt(int value, int lo, int hi, string key, int literal)
    {
        int fallback = FallbackInt(key, literal, lo, hi);
        return value < lo || value > hi ? fallback : value;
    }

    static string ReadText(string key, string literal, bool emptyOk)
    {
        string fallback = FallbackText(key, literal, emptyOk);
        string value = GovernanceStore.Get(key).Trim();
        if (value.Length > 0) return value;
        return emptyOk ? "" : fallback;
    }

    static int ReadInt(string key, int lo, int hi, int literal)
    {
        int fallback = FallbackInt(key, literal, lo, hi);
        if (!int.TryParse(GovernanceStore.Get(key).Trim(), NumberStyles.Integer, CultureInfo.InvariantCulture, out int value))
            return fallback;
        return value < lo || value > hi ? fallback : value;
    }

    static string FallbackText(string key, string literal, bool emptyOk)
    {
        string value = SchemaMigrator.PolicyDefaults.GetValueOrDefault(key) ?? "";
        if (value.Length == 0 && !emptyOk) return literal;
        return value;
    }

    static int FallbackInt(string key, int literal, int lo, int hi)
    {
        if (int.TryParse(SchemaMigrator.PolicyDefaults.GetValueOrDefault(key), NumberStyles.Integer, CultureInfo.InvariantCulture, out int value)
            && value >= lo && value <= hi)
            return value;
        return literal;
    }

    /// <summary>小写十六进制。哈希输入是 UTF-8 的 saltHex + ":" + code，与 zero_liantiao._hash 一致。</summary>
    static string Hash(string saltHex, string code)
    {
        byte[] raw = SHA256.HashData(Encoding.UTF8.GetBytes(saltHex + ":" + code));
        return Hex(raw);
    }

    static string Hex(byte[] data) => Convert.ToHexString(data).ToLowerInvariant();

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

    static void Exec(SqliteConnection c, SqliteTransaction tx, string sql, params (string, object)[] ps)
    {
        using var cmd = c.CreateCommand();
        cmd.Transaction = tx;
        cmd.CommandText = sql;
        foreach (var (k, v) in ps) cmd.Parameters.AddWithValue(k, v);
        cmd.ExecuteNonQuery();
    }
}
