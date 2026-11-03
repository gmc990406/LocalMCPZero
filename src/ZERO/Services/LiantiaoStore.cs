using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace ZERO.Services;

/// <summary>联调设置与协调码的界面侧读写。策略键走 GovernanceStore.Get/Set；协调码只存盐和哈希，明文只出现在返回值里。</summary>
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

public sealed record LiantiaoCheck(string Key, string Name, bool Ok, string Reason, string Fix, int Ms);

/// <summary>界面读取的联调会话。dispatcher_key 只给绑定判断用，界面应显示 ConnTag，不要把 key 写进日志。</summary>
public sealed record LiantiaoSession(
    string Id,
    string State,
    string Dispatcher,
    string Executor,
    string DispatcherKey,
    string DispatcherDisplay,
    string ConnTag,
    double OpenedAt,
    double ExpiresAt,
    double ClosedAt,
    string CloseReason,
    long Revision,
    bool RecheckRequested,
    int ExtendRequested,
    double CheckedAt,
    string LoginVia,
    IReadOnlyList<LiantiaoCheck> Checks)
{
    public DateTime OpenedLocal => OpenedAt > 0 ? MemoryStore.ToLocal(OpenedAt) : default;
    public DateTime ExpiresLocal => ExpiresAt > 0 ? MemoryStore.ToLocal(ExpiresAt) : default;
    public DateTime? ClosedLocal => ClosedAt > 0 ? MemoryStore.ToLocal(ClosedAt) : null;
    public bool Released => State == "active";
    public string StateLabel => LiantiaoStore.StateText(State);
}

public sealed record LiantiaoRejection(long Id, double Ts, string Source, string ConnTag, string Action, string Reason, string Detail)
{
    public DateTime When => Ts > 0 ? MemoryStore.ToLocal(Ts) : default;
}

public sealed record LiantiaoProgress(double T, string Text)
{
    public DateTime When => T > 0 ? MemoryStore.ToLocal(T) : default;
}

/// <summary>看板一行和详情三段。dispatcher_key 只给绑定判断，界面不要把它写进日志。</summary>
public sealed record LiantiaoTask(
    string Id,
    string SessionId,
    string GovTaskId,
    string Title,
    string Prompt,
    string Workdir,
    string Acceptance,
    string Worktree,
    string Branch,
    string State,
    bool IsSelfcheck,
    string DispatcherKey,
    string Dispatcher,
    string DispatcherDisplay,
    string ConnTag,
    string Executor,
    long? Pid,
    int? ExitCode,
    double? DurationSec,
    double? CostUsd,
    string Report,
    IReadOnlyList<string> ChangedFiles,
    string Status,
    string OutputPath,
    string OutputTail,
    IReadOnlyList<LiantiaoProgress> Progress,
    double CreatedAt,
    double StartedAt,
    double FinishedAt,
    long Revision,
    string FailReason,
    string FailFix,
    string AcceptanceStatus)
{
    public string StateLabel => LiantiaoStore.TaskStateText(State);
    public bool CountsInSummary => !IsSelfcheck;
    public DateTime CreatedLocal => CreatedAt > 0 ? MemoryStore.ToLocal(CreatedAt) : default;
    public DateTime? StartedLocal => StartedAt > 0 ? MemoryStore.ToLocal(StartedAt) : null;
    public DateTime? FinishedLocal => FinishedAt > 0 ? MemoryStore.ToLocal(FinishedAt) : null;
}

public sealed record LiantiaoParty(
    string SessionId,
    string DispatcherKey,
    string DispatcherName,
    string DispatcherVersion,
    string DispatcherDisplay,
    string ConnTag,
    string CallbackUrl,
    string Probe,
    bool Released,
    string Decision,
    bool ConfirmRequested,
    bool RejectRequested);

public sealed record LiantiaoExecutorProxy(string Name, string Mode, string Url);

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
        StoragePaths.Category("work"),
        ReadText("liantiao.grok_exe", @"C:\Users\Administrator\.grok\bin\grok.exe", false),
        ReadText("liantiao.proxy", "", true),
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
        GovernanceStore.Set("liantiao.workroot", StoragePaths.Category("work"));
        GovernanceStore.Set("liantiao.grok_exe", s.GrokExe);
        GovernanceStore.Set("liantiao.proxy", s.Proxy);
        GovernanceStore.Set("clients.online_minutes", s.OnlineMinutes.ToString(CultureInfo.InvariantCulture));
        GovernanceStore.Set("clients.auto_refresh_seconds", s.AutoRefreshSeconds.ToString(CultureInfo.InvariantCulture));
    }

    /// <summary>新建协调流程：每次都新建一个 awaiting_bind 会话，并只给它签发一张协调码。不顶掉其他会话的未使用码，也不在已有会话上换码。明文只返回给界面，不写日志、不写文件。</summary>
    public static (string sessionId, string code, DateTime expires) BeginCoordination()
    {
        var s = Settings();
        double now = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;
        string code = RandomNumberGenerator.GetInt32(0, 1_000_000).ToString("D6", CultureInfo.InvariantCulture);
        string saltHex = Hex(RandomNumberGenerator.GetBytes(16));
        string hash = Hash(saltHex, code);
        double exp = now + s.PasscodeMinutes * 60.0;
        using var c = Open();
        using var tx = c.BeginTransaction();
        try
        {
            string sid = NextSessionId(c, tx);
            double sessExp = now + s.SessionMinutes * 60.0;
            Exec(c, tx,
                "INSERT INTO liantiao_sessions(id, state, dispatcher, executor, dispatcher_key, dispatcher_display," +
                " conn_tag, opened_at, expires_at, closed_at, close_reason, check_json, recheck_requested," +
                " extend_requested, revision) VALUES($id,'awaiting_bind','','','','','',$o,$e,NULL,'','{}',0,0,1)",
                ("$id", sid), ("$o", now), ("$e", sessExp));
            Exec(c, tx,
                "INSERT INTO liantiao_passcodes(salt, hash, created_at, expires_at, attempts, session_id) VALUES($s,$h,$c,$e,0,$sid)",
                ("$s", saltHex), ("$h", hash), ("$c", now), ("$e", exp), ("$sid", sid));
            tx.Commit();
            return (sid, code, MemoryStore.ToLocal(exp));
        }
        catch
        {
            try { tx.Rollback(); } catch (SqliteException) { }
            throw;
        }
    }

    /// <summary>界面「新建协调流程」仍用这个签名。每次调用都会新建会话；协调码明文只在返回值里。</summary>
    public static (string code, DateTime expires) NewPasscode()
    {
        var got = BeginCoordination();
        return (got.code, got.expires);
    }

    /// <summary>给尚未结束的指定会话再追加一张协调码，不新建会话，也不作废任何未使用的码。会话不存在或已结束时返回 false，不写明文。界面按钮不调用它。</summary>
    public static bool TryIssueCode(string? sessionId, out string code, out DateTime expires)
    {
        code = "";
        expires = default;
        if (string.IsNullOrWhiteSpace(sessionId)) return false;
        var s = Settings();
        double now = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;
        string minted = RandomNumberGenerator.GetInt32(0, 1_000_000).ToString("D6", CultureInfo.InvariantCulture);
        string saltHex = Hex(RandomNumberGenerator.GetBytes(16));
        string hash = Hash(saltHex, minted);
        double exp = now + s.PasscodeMinutes * 60.0;
        using var c = Open();
        using var tx = c.BeginTransaction();
        try
        {
            using (var read = c.CreateCommand())
            {
                read.Transaction = tx;
                read.CommandText = "SELECT state, closed_at FROM liantiao_sessions WHERE id=$id";
                read.Parameters.AddWithValue("$id", sessionId.Trim());
                using var r = read.ExecuteReader();
                if (!r.Read()) { tx.Rollback(); return false; }
                string state = S(r, 0);
                bool closed = !r.IsDBNull(1);
                if (closed || state is "closed" or "expired" or "stopped") { tx.Rollback(); return false; }
            }
            Exec(c, tx,
                "INSERT INTO liantiao_passcodes(salt, hash, created_at, expires_at, attempts, session_id) VALUES($s,$h,$c,$e,0,$sid)",
                ("$s", saltHex), ("$h", hash), ("$c", now), ("$e", exp), ("$sid", sessionId.Trim()));
            tx.Commit();
            code = minted;
            expires = MemoryStore.ToLocal(exp);
            return true;
        }
        catch
        {
            try { tx.Rollback(); } catch (SqliteException) { }
            throw;
        }
    }

    public static string StateText(string? state) => state switch
    {
        "awaiting_bind" => "待绑定",
        "awaiting_confirm" => "待确认",
        "checking" => "自检中",
        "active" => "进行中",
        "check_failed" => "自检未通过",
        "closed" => "已关闭",
        "expired" => "已过期",
        "stopped" => "已紧急停止",
        _ => state ?? "",
    };

    public static string TaskStateText(string? state) => state switch
    {
        "queued" => "排队",
        "running" => "执行中",
        "done" => "完成",
        "failed" => "失败",
        "blocked" => "阻塞",
        "interrupted" => "中断",
        _ => state ?? "",
    };

    /// <summary>拒收原因码对应的中文。已经是中文的原因（会话编号不匹配等）原样返回。</summary>
    public static string ReasonText(string? reason) => reason switch
    {
        "LIANTIAO_DISABLED" => "联调已关闭",
        "SESSION_BUSY" => "已有进行中的联调会话",
        "CLOSE_OTHER_SESSION" => "其他会话的参与方不能关闭本会话",
        "CLOSE_EXECUTOR" => "执行方不能关闭会话",
        "CLOSE_UNBOUND" => "未绑定的调用方不能关闭会话",
        "其他会话的参与方不能关闭本会话" => "其他会话的参与方不能关闭本会话",
        "执行方不能关闭会话" => "执行方不能关闭会话",
        "未绑定的调用方不能关闭会话" => "未绑定的调用方不能关闭会话",
        "SESSION_UNBOUND" => "无法识别连接，需要保持同一 MCP 会话",
        "PASSCODE_WRONG" => "协调码错误",
        "PASSCODE_EXPIRED" => "协调码已过期",
        "PASSCODE_USED" => "协调码已使用",
        "PASSCODE_NONE" => "没有有效的协调码",
        "NOT_RELEASED" => "需要你自己去取结果，或者让 AI 来查",
        "PROBE_PENDING" => "接收能力探测尚未完成",
        "RELEASE_REJECTED" => "用户已拒绝放行",
        _ => reason ?? "",
    };

    /// <summary>全部尚未结束的会话，最近开的在前。卡片列表用它同时显示多个进行中的会话。</summary>
    public static List<LiantiaoSession> LiveSessions()
    {
        var list = new List<LiantiaoSession>();
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT " + SessionCols + @" FROM liantiao_sessions
            WHERE state IN ('active','awaiting_confirm','awaiting_bind','checking','check_failed')
            ORDER BY opened_at DESC";
        using var r = cmd.ExecuteReader();
        while (r.Read()) list.Add(ReadSession(r));
        return list;
    }

    /// <summary>进行中的会话：active 优先，其次待确认、待绑定。多个并存时只返回优先级最高的一个，页头计数请用 LiveSessions。</summary>
    public static LiantiaoSession? CurrentSession()
    {
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT " + SessionCols + @" FROM liantiao_sessions
            WHERE state IN ('active','awaiting_confirm','awaiting_bind','checking','check_failed')
            ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'awaiting_confirm' THEN 1 WHEN 'awaiting_bind' THEN 2 WHEN 'checking' THEN 3 ELSE 4 END, opened_at DESC
            LIMIT 1";
        using var r = cmd.ExecuteReader();
        return r.Read() ? ReadSession(r) : null;
    }

    public static List<LiantiaoSession> Sessions(int limit)
    {
        int n = limit < 1 ? 50 : Math.Min(limit, 200);
        var list = new List<LiantiaoSession>();
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT " + SessionCols + " FROM liantiao_sessions ORDER BY opened_at DESC LIMIT $n";
        cmd.Parameters.AddWithValue("$n", n);
        using var r = cmd.ExecuteReader();
        while (r.Read()) list.Add(ReadSession(r));
        return list;
    }

    /// <summary>sessionId 为空时返回最近的拒收。否则按详情、原因、动作里出现的会话编号过滤。</summary>
    public static List<LiantiaoRejection> Rejections(string? sessionId, int limit)
    {
        int n = limit < 1 ? 50 : Math.Min(limit, 500);
        string sid = (sessionId ?? "").Trim();
        var list = new List<LiantiaoRejection>();
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT id, ts, source, conn_tag, action, reason, detail FROM liantiao_rejections";
        if (sid.Length > 0)
        {
            cmd.CommandText += " WHERE instr(detail, $sid)>0 OR instr(reason, $sid)>0 OR instr(action, $sid)>0";
            cmd.Parameters.AddWithValue("$sid", sid);
        }
        cmd.CommandText += " ORDER BY id DESC LIMIT $n";
        cmd.Parameters.AddWithValue("$n", n);
        using var r = cmd.ExecuteReader();
        while (r.Read())
        {
            list.Add(new LiantiaoRejection(L(r, 0), D(r, 1), S(r, 2), S(r, 3), S(r, 4), S(r, 5), S(r, 6)));
        }
        return list;
    }

    /// <summary>每个会话的正式任务数（不含自检）。历史列表用一次查询，避免逐条再查。</summary>
    public static Dictionary<string, int> FormalTaskCounts()
    {
        var map = new Dictionary<string, int>();
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT session_id, COUNT(*) FROM liantiao_tasks WHERE is_selfcheck=0 GROUP BY session_id";
        using var r = cmd.ExecuteReader();
        while (r.Read())
        {
            string id = S(r, 0);
            if (id.Length > 0) map[id] = (int)L(r, 1);
        }
        return map;
    }

    /// <summary>按会话列出任务，含自检任务。调用方用 CountsInSummary 决定是否计入汇总。</summary>
    public static List<LiantiaoTask> Tasks(string? sessionId)
    {
        var list = new List<LiantiaoTask>();
        string sid = (sessionId ?? "").Trim();
        if (sid.Length == 0) return list;
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = TaskSelect + " WHERE t.session_id=$sid ORDER BY t.created_at, t.id";
        cmd.Parameters.AddWithValue("$sid", sid);
        using var r = cmd.ExecuteReader();
        while (r.Read()) list.Add(ReadTask(r));
        return list;
    }

    /// <summary>单个任务的三段详情。最近输出摘要读输出文件末尾，不另存一份。</summary>
    public static LiantiaoTask? Task(string? id)
    {
        if (string.IsNullOrWhiteSpace(id)) return null;
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = TaskSelect + " WHERE t.id=$id";
        cmd.Parameters.AddWithValue("$id", id.Trim());
        using var r = cmd.ExecuteReader();
        return r.Read() ? ReadTask(r) : null;
    }

    const string TaskSelect =
        "SELECT t.id, t.session_id, t.gov_task_id, t.title, t.prompt, t.workdir, t.acceptance, t.worktree, t.branch," +
        " t.state, t.is_selfcheck, t.dispatcher_key, t.executor, t.pid, t.exit_code, t.duration_sec, t.cost_usd, t.report," +
        " t.changed_files_json, t.status, t.output_path, t.progress_json, t.created_at, t.started_at, t.finished_at, t.revision," +
        " s.dispatcher, s.dispatcher_display, s.conn_tag, t.fail_reason, t.fail_fix, t.acceptance_status" +
        " FROM liantiao_tasks t LEFT JOIN liantiao_sessions s ON s.id=t.session_id";

    static LiantiaoTask ReadTask(SqliteDataReader r)
    {
        string output = S(r, 20);
        return new LiantiaoTask(
            S(r, 0), S(r, 1), S(r, 2), S(r, 3), S(r, 4), S(r, 5), S(r, 6), S(r, 7), S(r, 8),
            S(r, 9), L(r, 10) != 0, S(r, 11), S(r, 26), S(r, 27), S(r, 28), S(r, 12),
            NLong(r, 13), NInt(r, 14), NDouble(r, 15), NDouble(r, 16), S(r, 17),
            ParseFiles(S(r, 18)), S(r, 19), output, OutputTail(output), ParseProgress(S(r, 21)),
            D(r, 22), D(r, 23), D(r, 24), L(r, 25), S(r, 29), S(r, 30),
            string.IsNullOrWhiteSpace(S(r, 31)) ? "PENDING" : S(r, 31));
    }

    static List<string> ParseFiles(string json)
    {
        var list = new List<string>();
        if (string.IsNullOrWhiteSpace(json)) return list;
        try
        {
            using var doc = JsonDocument.Parse(json);
            if (doc.RootElement.ValueKind != JsonValueKind.Array) return list;
            foreach (var el in doc.RootElement.EnumerateArray())
            {
                if (el.ValueKind == JsonValueKind.String) list.Add(el.GetString() ?? "");
                else if (el.ValueKind == JsonValueKind.Object)
                {
                    string flag = JStr(el, "status");
                    string path = JStr(el, "path");
                    if (path.Length == 0) path = JStr(el, "file");
                    list.Add(string.IsNullOrEmpty(flag) ? path : flag + " " + path);
                }
            }
        }
        catch (JsonException) { }
        return list;
    }

    static List<LiantiaoProgress> ParseProgress(string json)
    {
        var list = new List<LiantiaoProgress>();
        if (string.IsNullOrWhiteSpace(json)) return list;
        try
        {
            using var doc = JsonDocument.Parse(json);
            if (doc.RootElement.ValueKind != JsonValueKind.Array) return list;
            foreach (var el in doc.RootElement.EnumerateArray())
            {
                if (el.ValueKind != JsonValueKind.Object) continue;
                double t = 0;
                if (el.TryGetProperty("t", out var at) && at.ValueKind == JsonValueKind.Number) t = at.GetDouble();
                list.Add(new LiantiaoProgress(t, JStr(el, "text")));
            }
        }
        catch (JsonException) { }
        return list;
    }

    static string OutputTail(string path)
    {
        if (string.IsNullOrWhiteSpace(path)) return "";
        try
        {
            if (!File.Exists(path)) return "";
            using var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
            if (fs.Length == 0) return "";
            int take = (int)Math.Min(8192, fs.Length);
            fs.Seek(-take, SeekOrigin.End);
            var buf = new byte[take];
            int n = fs.Read(buf, 0, take);
            string text = Encoding.UTF8.GetString(buf, 0, n);
            return text.Length > 4000 ? text[^4000..] : text;
        }
        catch (IOException) { return ""; }
        catch (UnauthorizedAccessException) { return ""; }
    }

    static long? NLong(SqliteDataReader r, int i) => r.IsDBNull(i) ? null : r.GetInt64(i);
    static int? NInt(SqliteDataReader r, int i) => r.IsDBNull(i) ? null : r.GetInt32(i);
    static double? NDouble(SqliteDataReader r, int i) => r.IsDBNull(i) ? null : r.GetDouble(i);

    /// <summary>只对自检中或自检失败的会话写下重新自检意图。Python sweep 才会重跑。</summary>
    public static bool RequestRecheck(string? id)
    {
        if (string.IsNullOrWhiteSpace(id)) return false;
        return TryMutate(id, state => state is "checking" or "check_failed",
            "UPDATE liantiao_sessions SET recheck_requested=1, revision=revision+1 WHERE id=$id AND revision=$rev AND state=$state");
    }

    /// <summary>写下延长意图（extend_requested=1）。minutes 只接受 1–30；sweep 固定加 30 分钟，总时长不超过 12 小时。</summary>
    public static bool RequestExtend(string? id, int minutes)
    {
        if (string.IsNullOrWhiteSpace(id) || minutes <= 0 || minutes > 30) return false;
        return TryMutate(id, state => state is "awaiting_bind" or "awaiting_confirm" or "checking" or "active" or "check_failed",
            "UPDATE liantiao_sessions SET extend_requested=1, revision=revision+1 WHERE id=$id AND revision=$rev AND state=$state");
    }

    /// <summary>把会话标为 closed，不写 closed_at。Python sweep 看到 closed 且 closed_at 为空时才收尾（钩子、审计）。</summary>
    public static bool CloseSession(string? id, string? reason)
    {
        if (string.IsNullOrWhiteSpace(id)) return false;
        string why = string.IsNullOrWhiteSpace(reason) ? "手动关闭" : reason.Trim();
        if (why.Length > 200) why = why[..200];
        return TryMutate(id, state => state is "awaiting_bind" or "awaiting_confirm" or "checking" or "active" or "check_failed",
            "UPDATE liantiao_sessions SET state='closed', close_reason=$why, recheck_requested=0, extend_requested=0, revision=revision+1 WHERE id=$id AND revision=$rev AND state=$state",
            ("$why", why));
    }

    const string SessionCols =
        "id, state, dispatcher, executor, dispatcher_key, dispatcher_display, conn_tag, opened_at, expires_at, closed_at, close_reason, check_json, recheck_requested, extend_requested, revision";

    static bool TryMutate(string id, Func<string, bool> allow, string sql, params (string, object)[] extra)
    {
        for (int attempt = 0; attempt < 2; attempt++)
        {
            using var c = Open();
            using var tx = c.BeginTransaction();
            try
            {
                string state;
                long rev;
                using (var read = c.CreateCommand())
                {
                    read.Transaction = tx;
                    read.CommandText = "SELECT state, revision FROM liantiao_sessions WHERE id=$id";
                    read.Parameters.AddWithValue("$id", id);
                    using var r = read.ExecuteReader();
                    if (!r.Read())
                    {
                        tx.Rollback();
                        return false;
                    }
                    state = S(r, 0);
                    rev = L(r, 1);
                }
                if (!allow(state))
                {
                    tx.Rollback();
                    return false;
                }
                using var cmd = c.CreateCommand();
                cmd.Transaction = tx;
                cmd.CommandText = sql;
                cmd.Parameters.AddWithValue("$id", id);
                cmd.Parameters.AddWithValue("$rev", rev);
                cmd.Parameters.AddWithValue("$state", state);
                foreach (var (k, v) in extra) cmd.Parameters.AddWithValue(k, v);
                if (cmd.ExecuteNonQuery() == 1)
                {
                    tx.Commit();
                    return true;
                }
                tx.Rollback();
            }
            catch
            {
                try { tx.Rollback(); } catch (SqliteException) { }
                throw;
            }
        }
        return false;
    }

    static LiantiaoSession ReadSession(SqliteDataReader r)
    {
        var parsed = ParseChecks(S(r, 11));
        return new LiantiaoSession(
            S(r, 0), S(r, 1), S(r, 2), S(r, 3), S(r, 4), S(r, 5), S(r, 6),
            D(r, 7), D(r, 8), D(r, 9), S(r, 10), L(r, 14),
            L(r, 12) != 0, (int)L(r, 13), parsed.CheckedAt, parsed.LoginVia, parsed.Items);
    }

    readonly struct ParsedChecks
    {
        public ParsedChecks(IReadOnlyList<LiantiaoCheck> items, double checkedAt, string loginVia)
        {
            Items = items;
            CheckedAt = checkedAt;
            LoginVia = loginVia;
        }
        public IReadOnlyList<LiantiaoCheck> Items { get; }
        public double CheckedAt { get; }
        public string LoginVia { get; }
    }

    static ParsedChecks ParseChecks(string json)
    {
        var items = new List<LiantiaoCheck>();
        if (string.IsNullOrWhiteSpace(json)) return new ParsedChecks(items, 0, "");
        try
        {
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            double checkedAt = 0;
            string via = "";
            JsonElement array;
            if (root.ValueKind == JsonValueKind.Array)
            {
                array = root;
            }
            else if (root.ValueKind == JsonValueKind.Object)
            {
                if (root.TryGetProperty("checked_at", out var at) && at.ValueKind == JsonValueKind.Number)
                    checkedAt = at.GetDouble();
                if (root.TryGetProperty("login_via", out var login) && login.ValueKind == JsonValueKind.String)
                    via = login.GetString() ?? "";
                if (!root.TryGetProperty("items", out array) || array.ValueKind != JsonValueKind.Array)
                    return new ParsedChecks(items, checkedAt, via);
            }
            else
            {
                return new ParsedChecks(items, 0, "");
            }
            foreach (var el in array.EnumerateArray())
            {
                if (el.ValueKind != JsonValueKind.Object) continue;
                int ms = 0;
                if (el.TryGetProperty("ms", out var msEl) && msEl.ValueKind == JsonValueKind.Number && msEl.TryGetInt32(out int n))
                    ms = n;
                items.Add(new LiantiaoCheck(JStr(el, "key"), JStr(el, "name"), IsOk(el), JStr(el, "reason"), JStr(el, "fix"), ms));
            }
            return new ParsedChecks(items, checkedAt, via);
        }
        catch (JsonException)
        {
            return new ParsedChecks(items, 0, "");
        }
    }

    static bool IsOk(JsonElement el)
    {
        if (!el.TryGetProperty("ok", out var ok)) return false;
        if (ok.ValueKind == JsonValueKind.True) return true;
        if (ok.ValueKind == JsonValueKind.Number && ok.TryGetInt32(out int n)) return n != 0;
        return false;
    }

    static string JStr(JsonElement el, string name)
    {
        if (!el.TryGetProperty(name, out var value)) return "";
        return value.ValueKind == JsonValueKind.String ? value.GetString() ?? "" : "";
    }

    static string S(SqliteDataReader r, int i) => r.IsDBNull(i) ? "" : r.GetString(i);
    static double D(SqliteDataReader r, int i) => r.IsDBNull(i) ? 0 : r.GetDouble(i);
    static long L(SqliteDataReader r, int i) => r.IsDBNull(i) ? 0 : r.GetInt64(i);

    static LiantiaoSettings Clamp(LiantiaoSettings s) => new(
        s.Enabled,
        string.IsNullOrWhiteSpace(s.Dispatcher) ? FallbackText("liantiao.dispatcher", "grok_bot", false) : s.Dispatcher.Trim(),
        string.IsNullOrWhiteSpace(s.Executor) ? FallbackText("liantiao.executor", "grok_build", false) : s.Executor.Trim(),
        ClampInt(s.MaxParallel, ParallelLo, ParallelHi, "liantiao.max_parallel", 2),
        ClampInt(s.SessionMinutes, SessionLo, SessionHi, "liantiao.session_minutes", 120),
        ClampInt(s.PasscodeMinutes, PassLo, PassHi, "liantiao.passcode_minutes", 10),
        string.IsNullOrWhiteSpace(s.Workroot) ? "" : s.Workroot.Trim(),
        string.IsNullOrWhiteSpace(s.GrokExe) ? FallbackText("liantiao.grok_exe", @"C:\Users\Administrator\.grok\bin\grok.exe", false) : s.GrokExe.Trim(),
        string.IsNullOrWhiteSpace(s.Proxy) ? "" : s.Proxy.Trim(),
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

    /// <summary>界面确认或拒绝某个派单方。只写意图，由 Python sweep 执行。</summary>
    public static bool RequestPartyDecision(string? sessionId, string? dispatcherKey, bool accept)
    {
        if (string.IsNullOrWhiteSpace(sessionId) || string.IsNullOrWhiteSpace(dispatcherKey)) return false;
        string col = accept ? "confirm_requested" : "reject_requested";
        string other = accept ? "reject_requested" : "confirm_requested";
        double now = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "UPDATE liantiao_parties SET " + col + "=1, " + other + "=0, updated_at=$n WHERE session_id=$s AND dispatcher_key=$k";
        cmd.Parameters.AddWithValue("$n", now);
        cmd.Parameters.AddWithValue("$s", sessionId.Trim());
        cmd.Parameters.AddWithValue("$k", dispatcherKey);
        return cmd.ExecuteNonQuery() > 0;
    }

    public static List<LiantiaoParty> Parties(string? sessionId)
    {
        var list = new List<LiantiaoParty>();
        if (string.IsNullOrWhiteSpace(sessionId)) return list;
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT " + PartyCols + " FROM liantiao_parties WHERE session_id=$s ORDER BY id";
        cmd.Parameters.AddWithValue("$s", sessionId.Trim());
        using var r = cmd.ExecuteReader();
        while (r.Read()) list.Add(ReadParty(r));
        return list;
    }

    /// <summary>参与方按最近更新排列。设置页自行藏起已拒绝和已结束的会话，看板的联调记录负责展示。</summary>
    public static List<LiantiaoParty> RecentParties(int limit)
    {
        int n = limit < 1 ? 40 : Math.Min(limit, 200);
        var list = new List<LiantiaoParty>();
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT " + PartyCols + " FROM liantiao_parties ORDER BY updated_at DESC, id DESC LIMIT $n";
        cmd.Parameters.AddWithValue("$n", n);
        using var r = cmd.ExecuteReader();
        while (r.Read()) list.Add(ReadParty(r));
        return list;
    }

    const string PartyCols =
        "session_id, dispatcher_key, dispatcher_name, dispatcher_version, dispatcher_display," +
        " conn_tag, callback_url, probe, released, decision, confirm_requested, reject_requested";

    static LiantiaoParty ReadParty(SqliteDataReader r) => new(
        S(r, 0), S(r, 1), S(r, 2), S(r, 3), S(r, 4), S(r, 5), S(r, 6), S(r, 7),
        L(r, 8) != 0, S(r, 9), L(r, 10) != 0, L(r, 11) != 0);

    /// <summary>设置页列出执行方代理。任务里出现过、但还没有代理行的名字按默认 system、空地址补上。</summary>
    public static List<LiantiaoExecutorProxy> ExecutorProxies()
    {
        var map = new Dictionary<string, LiantiaoExecutorProxy>(StringComparer.Ordinal);
        using var c = Open();
        using (var cmd = c.CreateCommand())
        {
            cmd.CommandText = "SELECT name, proxy_mode, proxy_url FROM liantiao_executors";
            using var r = cmd.ExecuteReader();
            while (r.Read())
            {
                string name = S(r, 0);
                if (name.Length == 0) continue;
                string mode = S(r, 1);
                if (mode is not ("system" or "off" or "custom")) mode = "system";
                map[name] = new LiantiaoExecutorProxy(name, mode, S(r, 2));
            }
        }
        using (var cmd = c.CreateCommand())
        {
            cmd.CommandText = "SELECT DISTINCT executor FROM liantiao_tasks WHERE trim(executor)<>''";
            using var r = cmd.ExecuteReader();
            while (r.Read())
            {
                string name = CanonExecutor(S(r, 0));
                if (name.Length == 0 || map.ContainsKey(name)) continue;
                map[name] = new LiantiaoExecutorProxy(name, "system", "");
            }
        }
        var list = new List<LiantiaoExecutorProxy>(map.Values);
        list.Sort((a, b) => string.Compare(a.Name, b.Name, StringComparison.Ordinal));
        return list;
    }

    public static LiantiaoExecutorProxy ExecutorProxy(string? name)
    {
        string canon = CanonExecutor(name);
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT proxy_mode, proxy_url FROM liantiao_executors WHERE name=$n";
        cmd.Parameters.AddWithValue("$n", canon);
        using var r = cmd.ExecuteReader();
        if (!r.Read()) return new LiantiaoExecutorProxy(canon, "system", "");
        string mode = S(r, 0);
        if (mode is not ("system" or "off" or "custom")) mode = "system";
        return new LiantiaoExecutorProxy(canon, mode, S(r, 1));
    }

    public static void SetExecutorProxy(string? name, string? mode, string? url)
    {
        string canon = CanonExecutor(name);
        string modeS = (mode ?? "").Trim().ToLowerInvariant();
        if (modeS is not ("system" or "off" or "custom")) modeS = "system";
        double now = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;
        string stored = url ?? "";
        if (stored.Length > 500) stored = stored[..500];
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "INSERT INTO liantiao_executors(name, proxy_mode, proxy_url, updated_at) VALUES($n,$m,$u,$t)" +
            " ON CONFLICT(name) DO UPDATE SET proxy_mode=excluded.proxy_mode, proxy_url=excluded.proxy_url, updated_at=excluded.updated_at";
        cmd.Parameters.AddWithValue("$n", canon);
        cmd.Parameters.AddWithValue("$m", modeS);
        cmd.Parameters.AddWithValue("$u", stored);
        cmd.Parameters.AddWithValue("$t", now);
        cmd.ExecuteNonQuery();
    }

    static string CanonExecutor(string? name)
    {
        string text = (name ?? "").Trim();
        if (text.Length == 0) return "grok_build";
        string folded = text.ToLowerInvariant().Replace(' ', '_').Replace('-', '_');
        if (folded is "grok_build" or "grokbuild") return "grok_build";
        return text.Length > 80 ? text[..80] : text;
    }

    static string NextSessionId(SqliteConnection c, SqliteTransaction tx)
    {
        string day = DateTime.Now.ToString("yyyyMMdd", CultureInfo.InvariantCulture);
        string prefix = "LT-" + day + "-";
        int best = 0;
        using var cmd = c.CreateCommand();
        cmd.Transaction = tx;
        cmd.CommandText = "SELECT id FROM liantiao_sessions WHERE id LIKE $p";
        cmd.Parameters.AddWithValue("$p", prefix + "%");
        using var r = cmd.ExecuteReader();
        while (r.Read())
        {
            string id = r.IsDBNull(0) ? "" : r.GetString(0);
            if (id.Length <= prefix.Length) continue;
            string tail = id[prefix.Length..];
            if (int.TryParse(tail, NumberStyles.Integer, CultureInfo.InvariantCulture, out int n) && n > best)
                best = n;
        }
        return prefix + (best + 1).ToString("00", CultureInfo.InvariantCulture);
    }

    /// <summary>小写十六进制。哈希输入是 UTF-8 的 saltHex + ":" + code，与 zero_liantiao._hash 一致。</summary>
    static string Hash(string saltHex, string code)
    {
        byte[] raw = SHA256.HashData(Encoding.UTF8.GetBytes(saltHex + ":" + code));
        return Hex(raw);
    }

    static string Hex(byte[] data) => Convert.ToHexString(data).ToLowerInvariant();

    /// <summary>Grok Automation Webhook。只返回地址和是否已配置密钥，不返回密钥本身。</summary>
    public static (string Url, bool SecretSet) Webhook()
    {
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT url, secret FROM liantiao_webhook WHERE id=1";
        using var r = cmd.ExecuteReader();
        if (!r.Read()) return ("", false);
        string url = r.IsDBNull(0) ? "" : r.GetString(0);
        string secret = r.IsDBNull(1) ? "" : r.GetString(1);
        return (url.Trim(), secret.Trim().Length >= 16);
    }

    /// <summary>保存通知地址。secret 为空且 keepSecret 时保留原密钥。失败原因不含密钥。</summary>
    public static bool SaveWebhook(string? url, string? secret, bool keepSecret, out string error)
    {
        error = "";
        string urlText = (url ?? "").Trim();
        string secretText = (secret ?? "").Trim();
        if (urlText.Length > 0 && !WebhookUrlOk(urlText))
        {
            error = "通知地址必须是 https，并且不能是本机或内网地址";
            return false;
        }
        if (secretText.Length > 0 && secretText.Length < 16)
        {
            error = "签名密钥太短";
            return false;
        }
        using var c = Open();
        string stored = secretText;
        if (stored.Length == 0 && keepSecret)
        {
            using var read = c.CreateCommand();
            read.CommandText = "SELECT secret FROM liantiao_webhook WHERE id=1";
            stored = read.ExecuteScalar() as string ?? "";
        }
        using var cmd = c.CreateCommand();
        cmd.CommandText = "INSERT INTO liantiao_webhook(id, url, secret, updated_at) VALUES(1,$u,$s,$t)" +
            " ON CONFLICT(id) DO UPDATE SET url=excluded.url, secret=excluded.secret, updated_at=excluded.updated_at";
        cmd.Parameters.AddWithValue("$u", urlText);
        cmd.Parameters.AddWithValue("$s", stored);
        cmd.Parameters.AddWithValue("$t", DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0);
        cmd.ExecuteNonQuery();
        return true;
    }

    public static void ClearWebhook()
    {
        using var c = Open();
        using var cmd = c.CreateCommand();
        cmd.CommandText = "INSERT INTO liantiao_webhook(id, url, secret, updated_at) VALUES(1,'','',$t)" +
            " ON CONFLICT(id) DO UPDATE SET url='', secret='', updated_at=excluded.updated_at";
        cmd.Parameters.AddWithValue("$t", DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0);
        cmd.ExecuteNonQuery();
    }

    static bool WebhookUrlOk(string url)
    {
        if (!Uri.TryCreate(url, UriKind.Absolute, out var uri)) return false;
        if (!string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase)) return false;
        if (!string.IsNullOrEmpty(uri.UserInfo)) return false;
        string host = uri.Host.Trim().Trim('[', ']');
        if (host.Length == 0) return false;
        if (host.Equals("localhost", StringComparison.OrdinalIgnoreCase)) return false;
        if (System.Net.IPAddress.TryParse(host, out var ip))
        {
            if (System.Net.IPAddress.IsLoopback(ip)) return false;
            if (ip.AddressFamily == System.Net.Sockets.AddressFamily.InterNetwork)
            {
                byte[] b = ip.GetAddressBytes();
                if (b[0] == 10 || b[0] == 127) return false;
                if (b[0] == 172 && b[1] >= 16 && b[1] <= 31) return false;
                if (b[0] == 192 && b[1] == 168) return false;
                if (b[0] == 169 && b[1] == 254) return false;
            }
        }
        return true;
    }

    /// <summary>事件投递。和任务执行、最终验收分开。读不到队列时显示未投递。</summary>
    public static string EventDelivery(string? taskId)
    {
        string id = (taskId ?? "").Trim();
        if (id.Length == 0) return "未投递";
        try
        {
            using var c = Open();
            using var cmd = c.CreateCommand();
            cmd.CommandText = "SELECT delivery_state, COUNT(*) FROM mcp_event_outbox WHERE task_id=$id GROUP BY delivery_state";
            cmd.Parameters.AddWithValue("$id", id);
            bool any = false, pending = false, failed = false, delivered = false;
            using var r = cmd.ExecuteReader();
            while (r.Read())
            {
                any = true;
                string state = S(r, 0);
                if (state == "pending" || state == "sending") pending = true;
                else if (state == "failed" || state == "dropped") failed = true;
                else if (state == "delivered") delivered = true;
            }
            if (!any) return "未投递";
            if (pending) return "投递中";
            if (failed && !delivered) return "投递失败";
            if (delivered) return "已投递";
            return "未投递";
        }
        catch (Exception)
        {
            return "未投递";
        }
    }

    /// <summary>本会话计划的一行摘要。没有计划表或没有计划时返回空。</summary>
    public static string PlanCaption(string? sessionId)
    {
        string sid = (sessionId ?? "").Trim();
        if (sid.Length == 0) return "";
        try
        {
            using var c = Open();
            using var cmd = c.CreateCommand();
            cmd.CommandText = "SELECT id, state, title FROM liantiao_plans WHERE session_id=$sid ORDER BY created_at DESC LIMIT 1";
            cmd.Parameters.AddWithValue("$sid", sid);
            using var r = cmd.ExecuteReader();
            if (!r.Read()) return "";
            string title = S(r, 2);
            if (title.Length == 0) title = S(r, 0);
            return "计划 " + S(r, 0) + " · " + title + " · " + S(r, 1);
        }
        catch (Exception)
        {
            return "";
        }
    }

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
