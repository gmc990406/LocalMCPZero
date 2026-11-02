using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Data.Sqlite;

namespace ZERO.Services;

/// <summary>
/// 视觉任务会话（visual_sessions / visual_events / visual_observations）的界面侧读写。
/// 规则与 Resources/zero_visual.py 一致：状态只经 Transition 改变，检查 revision，写一条带原因/触发/来源/操作者的事件；
/// 界面操作的来源一律记为 user。读操作全部放在后台线程并接受 CancellationToken，不阻塞 Dispatcher。
/// </summary>
public static class VisualSessionStore
{
    public static readonly string[] States =
        { "created", "initializing", "observing", "acting", "verifying", "recovering", "waiting_user", "paused",
          "suspected_disconnected", "completed", "failed", "cancelled", "abandoned" };
    public static readonly HashSet<string> Terminal = new() { "completed", "failed", "cancelled", "abandoned" };
    public static readonly HashSet<string> Active = new() { "created", "initializing", "observing", "acting", "verifying", "recovering" };

    static readonly Dictionary<string, string[]> Allowed = new()
    {
        ["created"] = new[] { "initializing", "failed", "cancelled" },
        ["initializing"] = new[] { "observing", "waiting_user", "paused", "suspected_disconnected", "failed", "cancelled" },
        ["observing"] = new[] { "acting", "verifying", "recovering", "waiting_user", "paused", "suspected_disconnected", "completed", "failed", "cancelled" },
        ["acting"] = new[] { "verifying", "observing", "recovering", "waiting_user", "paused", "suspected_disconnected", "failed", "cancelled" },
        ["verifying"] = new[] { "observing", "acting", "recovering", "waiting_user", "paused", "suspected_disconnected", "completed", "failed", "cancelled" },
        ["recovering"] = new[] { "observing", "waiting_user", "paused", "suspected_disconnected", "failed", "cancelled" },
        ["waiting_user"] = new[] { "observing", "recovering", "paused", "failed", "cancelled", "abandoned" },
        ["paused"] = new[] { "observing", "recovering", "failed", "cancelled", "abandoned" },
        ["suspected_disconnected"] = new[] { "recovering", "paused", "failed", "cancelled", "abandoned" },
    };

    public static string StateText(string s) => s switch
    {
        "created" => "已创建", "initializing" => "初始化中", "observing" => "观察中", "acting" => "执行中", "verifying" => "验证中",
        "recovering" => "恢复中", "waiting_user" => "等待用户", "paused" => "已暂停", "suspected_disconnected" => "疑似失联",
        "completed" => "已完成", "failed" => "失败", "cancelled" => "已取消", "abandoned" => "已超时/疑似遗弃", _ => s,
    };

    /// <summary>状态图标的资源键（Themes/ZeroIcons.xaml 的矢量图标；形状 + 文字，不只靠颜色，不依赖系统字体里的 Unicode 符号）</summary>
    public static string StateIconKey(string s) => s switch
    {
        "created" => "Icon.Circle", "initializing" => "Icon.Ring", "observing" => "Icon.Eye", "acting" => "Icon.Play",
        "verifying" or "completed" => "Icon.Check", "recovering" => "Icon.Refresh", "waiting_user" => "Icon.Hand", "paused" => "Icon.Pause",
        "suspected_disconnected" => "Icon.Warning", "failed" => "Icon.Error", "cancelled" => "Icon.Close", "abandoned" => "Icon.Clock",
        _ => "Icon.Info",
    };

    public sealed record VisualSession(
        string Id, string Mode, string State, long Revision, string Kind, string Goal, string TaskId, string Phase, string Owner, string OwnerSession,
        string Target, string TargetProcess, long OpCount, long RetryCount, string LastAction, string LastResultCode, string LastErrorCode,
        string LastError, string WaitReason, double QueuedAt, double CreatedAt, double StartedAt, double UpdatedAt, double FinishedAt,
        double ActivityAt, double HeartbeatAt, string Summary, string Outcome, string RecoveryStrategy, string LastObservationId)
    {
        public string Label => "vs-" + Id[..Math.Min(8, Id.Length)];
        /// <summary>AI / 会话的匿名标识：客户端名 + 会话标签前缀（不显示完整 owner_key）</summary>
        public string Who => (Owner.Length > 0 ? Owner : "AI") + (OwnerSession.Length > 0 ? " · " + Short(OwnerSession, 10) : "");
        public bool IsTerminal => Terminal.Contains(State);
        public double LastContact => Math.Max(Math.Max(HeartbeatAt, ActivityAt), CreatedAt);
        public double QueueSeconds => QueuedAt > 0 && StartedAt >= QueuedAt ? StartedAt - QueuedAt : 0;
        /// <summary>目标窗口标题（原文，仅界面显示用；复制诊断时打码）</summary>
        public string TargetTitle { get; init; } = "";
    }

    public sealed record VisualEvent(long Seq, double Ts, string Event, string From, string To, string Reason, string Trigger, string Source,
                                     string Actor, long Revision, string Detail, string TraceId)
    {
        public string Line => $"{Local(Ts):HH:mm:ss} #{Seq} r{Revision} · {SourceText(Source)} · {Event}" +
                              (From.Length > 0 || To.Length > 0 ? $" · {StateText(From)} → {StateText(To)}" : "") +
                              (Reason.Length > 0 ? $" · {Reason}" : "") + (Trigger.Length > 0 ? $"（{Trigger}）" : "");
    }

    public sealed record VisualObservation(string Id, double Ts, string Source, string Freshness, string CaptureFile, double Confidence,
                                           string ElementPath, long NodeCount, long WindowRevision, bool Pruned);

    /// <summary>MCP 服务写入的运行心跳：null = 没有或已过期（服务中断 / 未启动）</summary>
    public sealed record RuntimeHealth(double Ts, long Pid, int Helpers, int Browsers, double AgeSeconds)
    {
        public bool Fresh => AgeSeconds <= HealthStaleSeconds;
    }

    public const double HealthStaleSeconds = 20;

    public sealed record VisualStats(int Running, int Observing, int Waiting, int Recovering, int Disconnected, int Completed, int Failed, int Total);

    public sealed record Snapshot(List<VisualSession> Sessions, VisualStats Stats, RuntimeHealth? Health, bool Enabled, bool Stopped,
                                  double ActiveSeconds, double IdleSeconds, string? Error)
    {
        /// <summary>本次读取使用的条数上限</summary>
        public int Limit { get; init; } = DefaultListLimit;
        /// <summary>列表被上限截断（24 小时内的会话比显示的多）</summary>
        public bool Truncated => Sessions.Count >= Limit && Stats.Total > Sessions.Count;
    }

    public static string SourceText(string s) => s switch { "user" => "用户", "ai" => "AI", "system" => "系统", _ => s };
    static string Short(string s, int n) => s.Length <= n ? s : s[..n] + "…";
    internal static DateTime Local(double ts) => MemoryStore.ToLocal(ts);
    static double Now => DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;

    static SqliteConnection Open(bool write)
    {
        var path = GovernanceStore.DbPath;
        var c = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = path, Mode = write ? SqliteOpenMode.ReadWrite : SqliteOpenMode.ReadOnly, Pooling = false, DefaultTimeout = 10,
        }.ToString());
        c.Open();
        using (var cmd = c.CreateCommand()) { cmd.CommandText = "PRAGMA busy_timeout=10000;"; cmd.ExecuteNonQuery(); }
        return c;
    }

    static bool HasTable(SqliteConnection c, string name)
    {
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=$n";
        cmd.Parameters.AddWithValue("$n", name);
        return cmd.ExecuteScalar() != null;
    }

    static string S(SqliteDataReader r, string col) { int i = r.GetOrdinal(col); return r.IsDBNull(i) ? "" : Convert.ToString(r.GetValue(i)) ?? ""; }
    static double D(SqliteDataReader r, string col) { int i = r.GetOrdinal(col); return r.IsDBNull(i) ? 0 : Convert.ToDouble(r.GetValue(i)); }
    static long L(SqliteDataReader r, string col) { int i = r.GetOrdinal(col); return r.IsDBNull(i) ? 0 : Convert.ToInt64(r.GetValue(i)); }

    static VisualSession Read(SqliteDataReader r)
    {
        string target = "", proc = "", title = "";
        try
        {
            using var doc = JsonDocument.Parse(S(r, "target_json") is { Length: > 0 } t ? t : "{}");
            var o = doc.RootElement;
            string P(string k) => o.ValueKind == JsonValueKind.Object && o.TryGetProperty(k, out var v) ? (v.ValueKind == JsonValueKind.String ? v.GetString() ?? "" : v.ToString()) : "";
            proc = P("process");
            var url = P("url");
            title = P("title");
            target = proc.Length > 0 ? $"{proc}{(P("title") is { Length: > 0 } ti ? "「" + Short(ti, 40) + "」" : "")}"
                   : url.Length > 0 ? "浏览器 · " + Short(url, 60) : "";
            if (proc.Length == 0 && url.Length > 0) proc = "browser";
        }
        catch (JsonException) { }
        return new VisualSession(S(r, "id"), S(r, "mode"), S(r, "state"), L(r, "revision"), S(r, "kind"), S(r, "goal"), S(r, "task_id"), S(r, "phase"),
            S(r, "client_display"), S(r, "session_label"), target, proc, L(r, "op_count"), L(r, "retry_count"), S(r, "last_action"),
            S(r, "last_result_code"), S(r, "last_error_code"), S(r, "last_error"), S(r, "wait_reason"), D(r, "queued_at"), D(r, "created_at"),
            D(r, "started_at"), D(r, "updated_at"), D(r, "finished_at"), D(r, "activity_at"), D(r, "heartbeat_at"), S(r, "summary"),
            S(r, "outcome"), S(r, "recovery_strategy"), S(r, "last_observation_id")) { TargetTitle = title };
    }

    /// <summary>新鲜度：与 zero_visual.freshness 相同的口径</summary>
    public static (string Label, string Text) Freshness(VisualSession s, double activeSec, double idleSec, double? now = null)
    {
        double age = Math.Max(0, (now ?? Now) - s.LastContact);
        if (s.IsTerminal) return ("ended", "已结束");
        if (s.State == "suspected_disconnected") return ("stale", "疑似失联/未确认");
        if (age <= activeSec) return ("active", "最近活动");
        if (age <= idleSec) return ("idle", "空闲/等待确认");
        return ("stale", "无新视觉活动，疑似失联/未确认");
    }

    /// <summary>面板列表默认最多显示的条数（策略 visual.ui.list_limit 可改，取值范围 50–5000，超出范围按边界处理）</summary>
    public const int DefaultListLimit = 500;
    public const int MinListLimit = 50, MaxListLimit = 5000;
    public static int ClampListLimit(int limit) => Math.Clamp(limit, MinListLimit, MaxListLimit);

    /// <summary>读取面板数据：未结束的会话 + 最近 24 小时结束的会话（最多 limit 条；limit ≤ 0 时取策略 visual.ui.list_limit），以及统计和服务运行心跳。
    /// 列表被截断时 Sessions.Count &lt; Stats.Total。</summary>
    public static Task<Snapshot> LoadAsync(string mode, int limit, CancellationToken ct) => Task.Run(() => Load(mode, limit, ct), ct);

    public static Snapshot Load(string mode, int limit, CancellationToken ct)
    {
        var pol = SafePolicy();
        double act = double.TryParse(pol.GetValueOrDefault("visual.freshness.active_seconds"), out var a) ? a : 30;
        double idle = double.TryParse(pol.GetValueOrDefault("visual.freshness.idle_seconds"), out var b) ? b : 120;
        bool enabled = pol.GetValueOrDefault("visual_sessions.enabled", "1") is "1" or "true";
        bool stopped = pol.GetValueOrDefault("ui.stop") is "1" or "true";
        RuntimeHealth? health = ParseHealth(pol.GetValueOrDefault("runtime.visual_health." + mode));
        if (limit <= 0) limit = int.TryParse(pol.GetValueOrDefault("visual.ui.list_limit"), out var lim) ? lim : DefaultListLimit;
        var list = new List<VisualSession>();
        var stats = new VisualStats(0, 0, 0, 0, 0, 0, 0, 0);
        if (!File.Exists(GovernanceStore.DbPath)) return new Snapshot(list, stats, health, enabled, stopped, act, idle, "治理数据库不存在");
        ct.ThrowIfCancellationRequested();
        using var c = Open(false);
        if (!HasTable(c, "visual_sessions")) return new Snapshot(list, stats, health, enabled, stopped, act, idle, "数据库尚未升级到视觉会话版本（v2）");
        using (var cmd = c.CreateCommand())
        {
            cmd.CommandText = "SELECT * FROM visual_sessions WHERE mode=$m AND (state NOT IN ('completed','failed','cancelled','abandoned') OR updated_at>$since)" +
                              " ORDER BY CASE WHEN state IN ('completed','failed','cancelled','abandoned') THEN 1 ELSE 0 END, updated_at DESC LIMIT $lim";
            cmd.Parameters.AddWithValue("$m", mode);
            cmd.Parameters.AddWithValue("$since", Now - 24 * 3600);
            cmd.Parameters.AddWithValue("$lim", ClampListLimit(limit));
            using var r = cmd.ExecuteReader();
            while (r.Read()) { ct.ThrowIfCancellationRequested(); list.Add(Read(r)); }
        }
        using (var cmd = c.CreateCommand())
        {
            cmd.CommandText = "SELECT state, COUNT(*) FROM visual_sessions WHERE mode=$m AND (state NOT IN ('completed','failed','cancelled','abandoned') OR updated_at>$since) GROUP BY state";
            cmd.Parameters.AddWithValue("$m", mode);
            cmd.Parameters.AddWithValue("$since", Now - 24 * 3600);
            using var r = cmd.ExecuteReader();
            var by = new Dictionary<string, int>();
            while (r.Read()) by[r.GetString(0)] = r.GetInt32(1);
            int G(params string[] ks) => ks.Sum(k => by.GetValueOrDefault(k));
            stats = new VisualStats(G("created", "initializing", "acting", "verifying"), G("observing"), G("waiting_user", "paused"), G("recovering"),
                G("suspected_disconnected"), G("completed"), G("failed", "cancelled", "abandoned"), by.Values.Sum());
        }
        return new Snapshot(list, stats, health, enabled, stopped, act, idle, null) { Limit = ClampListLimit(limit) };
    }

    static Dictionary<string, string> SafePolicy()
    {
        try { return GovernanceStore.Policy(); }
        catch (Exception) { return new Dictionary<string, string>(SchemaMigrator.PolicyDefaults); }
    }

    public static RuntimeHealth? ParseHealth(string? json)
    {
        if (string.IsNullOrWhiteSpace(json)) return null;
        try
        {
            using var doc = JsonDocument.Parse(json);
            var o = doc.RootElement;
            double ts = o.GetProperty("ts").GetDouble();
            return new RuntimeHealth(ts, o.TryGetProperty("pid", out var p) ? p.GetInt64() : 0, o.TryGetProperty("helpers", out var h) ? h.GetInt32() : 0,
                o.TryGetProperty("browsers", out var br) ? br.GetInt32() : 0, Math.Max(0, Now - ts));
        }
        catch (Exception) { return null; }
    }

    /// <summary>按 ID 读取单个会话（托盘通知点击的会话不在当前列表里时用；不限时间范围）</summary>
    public static Task<VisualSession?> GetAsync(string sid, CancellationToken ct) => Task.Run(() =>
    {
        if (!File.Exists(GovernanceStore.DbPath)) return null;
        using var c = Open(false);
        if (!HasTable(c, "visual_sessions")) return null;
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT * FROM visual_sessions WHERE id=$s";
        cmd.Parameters.AddWithValue("$s", sid);
        using var r = cmd.ExecuteReader();
        ct.ThrowIfCancellationRequested();
        return r.Read() ? Read(r) : null;
    }, ct);

    /// <summary>会话事件（最新在前）；afterSeq &gt; 0 时只读 seq 更大的新事件（详情增量追加）</summary>
    public static Task<List<VisualEvent>> EventsAsync(string sid, int limit, CancellationToken ct, long afterSeq = 0) => Task.Run(() =>
    {
        var list = new List<VisualEvent>();
        using var c = Open(false);
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT seq, ts, event, from_state, to_state, reason, trigger, source, actor, revision, detail_json, trace_id FROM visual_events" +
                          " WHERE session_id=$s AND seq>$after ORDER BY seq DESC LIMIT $lim";
        cmd.Parameters.AddWithValue("$s", sid);
        cmd.Parameters.AddWithValue("$after", afterSeq);
        cmd.Parameters.AddWithValue("$lim", Math.Clamp(limit, 1, 5000));
        using var r = cmd.ExecuteReader();
        while (r.Read())
        {
            ct.ThrowIfCancellationRequested();
            list.Add(new VisualEvent(L(r, "seq"), D(r, "ts"), S(r, "event"), S(r, "from_state"), S(r, "to_state"), S(r, "reason"), S(r, "trigger"),
                S(r, "source"), S(r, "actor"), L(r, "revision"), S(r, "detail_json"), S(r, "trace_id")));
        }
        return list;
    }, ct);

    public static Task<VisualObservation?> LastObservationAsync(string sid, CancellationToken ct) => Task.Run(() =>
    {
        using var c = Open(false);
        using var cmd = c.CreateCommand();
        cmd.CommandText = "SELECT id, ts, source, freshness, capture_file, confidence, element_path, node_count, window_revision, pruned_at" +
                          " FROM visual_observations WHERE session_id=$s ORDER BY ts DESC LIMIT 1";
        cmd.Parameters.AddWithValue("$s", sid);
        using var r = cmd.ExecuteReader();
        ct.ThrowIfCancellationRequested();
        return r.Read()
            ? new VisualObservation(S(r, "id"), D(r, "ts"), S(r, "source"), S(r, "freshness"), S(r, "capture_file"), D(r, "confidence"),
                S(r, "element_path"), L(r, "node_count"), L(r, "window_revision"), D(r, "pruned_at") > 0)
            : null;
    }, ct);

    /// <summary>截图文件的完整路径（只允许在 jobs\ui_captures 之下；不存在或已清理返回 null）</summary>
    public static string? CapturePath(VisualObservation? o)
    {
        if (o == null || o.Pruned || string.IsNullOrEmpty(o.CaptureFile)) return null;
        var root = Path.GetFullPath(Environment.GetEnvironmentVariable("MCP_CAPTUREDIR") is { Length: > 0 } capture ? Path.Combine(capture, "ui")
            : Environment.GetEnvironmentVariable("MCP_JOBDIR") is { Length: > 0 } j ? Path.Combine(j, "ui_captures")
            : Path.Combine(StoragePaths.Category("captures"), "ui"));
        var full = Path.GetFullPath(Path.Combine(root, o.CaptureFile));
        if (!full.StartsWith(root.TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)) return null;
        return File.Exists(full) ? full : null;
    }

    // ====================== 用户操作（来源 = user） ======================
    public sealed class ControlException : Exception
    {
        public string Code { get; }
        public ControlException(string code, string message) : base(message) => Code = code;
    }

    /// <summary>用户在 ZERO 中暂停 / 恢复 / 取消会话。expectedRevision 必须等于当前 revision（界面显示后被 AI 改过就拒绝，提示刷新）。</summary>
    public static Task<long> ControlAsync(string sid, string action, long expectedRevision, CancellationToken ct = default) =>
        Task.Run(() => Control(sid, action, expectedRevision), ct);

    public static long Control(string sid, string action, long expectedRevision)
    {
        bool stopped = action == "resume" && GovernanceStore.GetBool("ui.stop");
        using var c = Open(true);
        using var tx = c.BeginTransaction(deferred: false);   // BEGIN IMMEDIATE：先拿写锁，读-判断-写原子
        string state; long rev; string wait;
        using (var cmd = c.CreateCommand())
        {
            cmd.Transaction = tx;
            cmd.CommandText = "SELECT state, revision, COALESCE(wait_reason,'') FROM visual_sessions WHERE id=$s";
            cmd.Parameters.AddWithValue("$s", sid);
            using var r = cmd.ExecuteReader();
            if (!r.Read()) throw new ControlException("VISUAL_SESSION_NOT_FOUND", "视觉会话不存在");
            state = r.GetString(0); rev = r.GetInt64(1); wait = r.GetString(2);
        }
        if (expectedRevision > 0 && expectedRevision != rev)
            throw new ControlException("REVISION_CONFLICT", $"会话刚被 AI 或系统修改（当前 revision {rev}，界面显示的是 {expectedRevision}），已刷新，请确认后再操作");
        string to; string reason; var sets = new Dictionary<string, object?>();
        switch (action)
        {
            case "pause":
                if (Terminal.Contains(state) || state == "paused") throw new ControlException("INVALID_TRANSITION", $"当前状态「{StateText(state)}」不能暂停");
                to = "paused"; reason = "用户在 ZERO 视觉工作台暂停";
                sets["wait_reason"] = "user_pause"; sets["phase"] = "用户暂停";
                break;
            case "resume":
                if (state is not ("paused" or "waiting_user" or "suspected_disconnected"))
                    throw new ControlException("INVALID_TRANSITION", $"当前状态「{StateText(state)}」不需要恢复");
                if (stopped) throw new ControlException("EMERGENCY_STOP", "紧急停止仍在生效，请先解除紧急停止");
                to = "recovering"; reason = "用户在 ZERO 视觉工作台恢复（AI 需要重新观察，旧坐标作废）";
                sets["phase"] = "需要重新观察"; sets["recovery_strategy"] = "reobserve"; sets["retry_count"] = 0L;
                break;
            case "cancel":
                if (Terminal.Contains(state)) throw new ControlException("SESSION_TERMINAL", $"会话已结束（{StateText(state)}）");
                to = "cancelled"; reason = "用户在 ZERO 视觉工作台取消";
                sets["outcome"] = "cancelled"; sets["cancel_requested"] = 1L; sets["phase"] = "已取消";
                break;
            default: throw new ArgumentException(action);
        }
        if (!Allowed.TryGetValue(state, out var ok) || !ok.Contains(to))
            throw new ControlException("INVALID_TRANSITION", $"当前状态「{StateText(state)}」不能转为「{StateText(to)}」");
        var t = Now;
        var cols = new Dictionary<string, object?> { ["state"] = to, ["revision"] = rev + 1, ["updated_at"] = t, ["activity_at"] = t };
        if (Terminal.Contains(to)) cols["finished_at"] = t;
        if (to is not ("waiting_user" or "paused")) cols["wait_reason"] = null;
        foreach (var kv in sets) cols[kv.Key] = kv.Value;
        using (var cmd = c.CreateCommand())
        {
            cmd.Transaction = tx;
            cmd.CommandText = $"UPDATE visual_sessions SET {string.Join(", ", cols.Keys.Select(k => $"{k}=${k}"))} WHERE id=$id AND revision=$rev";
            foreach (var kv in cols) cmd.Parameters.AddWithValue("$" + kv.Key, kv.Value ?? DBNull.Value);
            cmd.Parameters.AddWithValue("$id", sid);
            cmd.Parameters.AddWithValue("$rev", rev);
            if (cmd.ExecuteNonQuery() != 1) throw new ControlException("REVISION_CONFLICT", "会话刚被修改，请刷新后再操作");
        }
        using (var cmd = c.CreateCommand())
        {
            cmd.Transaction = tx;
            cmd.CommandText = "INSERT INTO visual_events(session_id, seq, ts, event, from_state, to_state, reason, trigger, source, actor, revision, detail_json, trace_id)" +
                              " VALUES($s, (SELECT COALESCE(MAX(seq),0)+1 FROM visual_events WHERE session_id=$s), $t, 'state', $f, $to, $r, $tr, 'user', 'ZERO 用户', $rev, $d, $trace)";
            cmd.Parameters.AddWithValue("$s", sid);
            cmd.Parameters.AddWithValue("$t", t);
            cmd.Parameters.AddWithValue("$f", state);
            cmd.Parameters.AddWithValue("$to", to);
            cmd.Parameters.AddWithValue("$r", reason);
            cmd.Parameters.AddWithValue("$tr", "zero_ui_" + action);
            cmd.Parameters.AddWithValue("$rev", rev + 1);
            cmd.Parameters.AddWithValue("$d", JsonSerializer.Serialize(new { action, wait_reason_before = wait }));
            cmd.Parameters.AddWithValue("$trace", Guid.NewGuid().ToString("N")[..16]);
            cmd.ExecuteNonQuery();
        }
        tx.Commit();
        return rev + 1;
    }

    /// <summary>
    /// 复制诊断：会话摘要 + 最近事件。包含 AI 填写的任务描述（goal）和原始状态码 / 事件码；
    /// 目标窗口标题一律打码（标题可能含文件名、网页标题等隐私）；网址只保留「协议://主机」，路径、查询参数、
    /// 片段和用户名/密码都去掉（MaskUrls）。不含截图内容、控件文字或任何凭据。
    /// </summary>
    public static string Diagnostics(VisualSession s, IEnumerable<VisualEvent> events, VisualObservation? obs)
    {
        string Mask(string text) => MaskUrls(s.TargetTitle.Length > 0 ? text.Replace(s.TargetTitle, MaskedTitle(s.TargetTitle), StringComparison.Ordinal)
                                                              .Replace(Short(s.TargetTitle, 40), MaskedTitle(s.TargetTitle), StringComparison.Ordinal) : text);
        var target = s.TargetProcess.Length > 0 && s.TargetProcess != "browser"
            ? s.TargetProcess + (s.TargetTitle.Length > 0 ? "「" + MaskedTitle(s.TargetTitle) + "」" : "") : BrowserTargetText(Mask(s.Target));
        var lines = new List<string>
        {
            $"视觉会话 {s.Label}（{s.Id}）· 模式 {s.Mode} · 类型 {s.Kind}",
            $"状态：{StateText(s.State)}（{s.State}）· revision {s.Revision} · 阶段 {Mask(s.Phase)}",
            $"目标：{target} · 任务：{Mask(s.Goal)}",
            $"AI：{s.Who} · 关联治理任务：{(s.TaskId.Length > 0 ? s.TaskId : "无")}",
            $"操作 {s.OpCount} 次 · 重试 {s.RetryCount} · 最后动作 {Mask(s.LastAction)} → {s.LastResultCode}",
            Mask($"错误：{s.LastErrorCode} {s.LastError}".TrimEnd()),
            $"等待原因：{s.WaitReason} · 恢复策略：{Mask(s.RecoveryStrategy)}",
            $"创建 {Fmt(s.CreatedAt)} · 开始 {Fmt(s.StartedAt)} · 最后活动 {Fmt(s.LastContact)} · 结束 {Fmt(s.FinishedAt)}",
        };
        if (obs != null)
            lines.Add($"最近观察：{obs.Id} · {Fmt(obs.Ts)} · 来源 {obs.Source} · 可信度 {obs.Confidence:0.00} · 窗口 revision {obs.WindowRevision} · {obs.Freshness}");
        lines.Add("事件（最新在前）：");
        lines.AddRange(events.Take(50).Select(e => "  " + Mask(e.Line) + (e.TraceId.Length > 0 ? $" [trace {e.TraceId}]" : "")));
        return string.Join(Environment.NewLine, lines);
    }

    // 主机：IPv6 字面量（[2001:db8::1]、[fe80::1%eth0]）或普通主机名 / IPv4（端口、路径、参数都不算主机）
    static readonly System.Text.RegularExpressions.Regex UrlRx = new(
        @"\b([A-Za-z][A-Za-z0-9+.\-]{1,15})://(?:[^\s/?#@「」<>""']*@)?(\[[0-9A-Fa-f:.]*(?:%[0-9A-Za-z.]+)?\]|[^\s/?#@:\[\]「」<>""'…，。；、（）！？]*)([^\s「」<>""'，。；、（）！？]*)",
        System.Text.RegularExpressions.RegexOptions.CultureInvariant);

    /// <summary>mailto:收件人@域名?参数 → mailto:…@域名（收件人和参数都去掉）</summary>
    static readonly System.Text.RegularExpressions.Regex MailtoRx = new(
        @"\b[Mm][Aa][Ii][Ll][Tt][Oo]:[^\s@/?#「」<>""'，。；、（）！？]*@(\[[0-9A-Fa-f:.]*\]|[A-Za-z0-9.\-]+)[^\s「」<>""'，。；、（）！？]*",
        System.Text.RegularExpressions.RegexOptions.CultureInvariant);

    /// <summary>常见文件扩展名：不带协议的「名字.扩展名/…」不当网址（.md / .sh / .py 也是真实顶级域名，这类网址只有带 www. 或协议时才识别）</summary>
    const string FileExts = "md|markdown|txt|log|py|pyc|pyw|cs|csproj|sln|xaml|resx|props|targets|config|js|mjs|cjs|ts|tsx|jsx|json|jsonl|xml|html|htm|css|ini|cfg|conf|yaml|yml|toml|csv|tsv|" +
                            "png|jpg|jpeg|gif|bmp|svg|webp|ico|pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|gz|tar|exe|dll|pdb|bat|cmd|sh|db|sqlite|bak|tmp|lock|dat|bin|" +
                            "cpp|hpp|go|rs|java|kt|rb|php|sql|wav|mp3|mp4|mov|avi|lnk";

    /// <summary>不带协议的网址（启发式）：
    /// ① www.开头的主机名，后面可有可无端口 / 路径 / 参数；
    /// ② 其他「主机名.字母顶级域」或 IPv4，必须紧跟 :端口 或 / ? # 才算网址（x.com/a?token=… → x.com），
    ///    顶级域是常见文件扩展名（report.md/…、notes.txt/…）的不算；
    /// 前面紧挨字母数字、点、横线、斜杠、反斜杠、百分号时不算（避免把路径 docs/RESULT.md、C:\a.b.json 中间一段当主机）。
    /// 所以普通中文、单独的文件名（report.md）、版本号（v1.2.3/…）、邮箱（a@b.com）不变；代价是「foo.bar/baz」这类写法会被当成网址只留 foo.bar</summary>
    static readonly System.Text.RegularExpressions.Regex BareUrlRx = new(
        @"(?<![A-Za-z0-9_.\-/\\%])(?:((?i:www)\.(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24})(?![A-Za-z0-9-])(?::\d{1,5})?(?:[/?#][^\s「」<>""'，。；、（）！？]*)?" +
        @"|((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+(?!(?i:" + FileExts + @")(?![A-Za-z]))[A-Za-z]{2,24}|(?:\d{1,3}\.){3}\d{1,3})(?::\d{1,5})?[/?#][^\s「」<>""'，。；、（）！？]*)",
        System.Text.RegularExpressions.RegexOptions.CultureInvariant);

    static string BareHost(System.Text.RegularExpressions.Match m) => m.Groups[1].Success ? m.Groups[1].Value : m.Groups[2].Value;

    /// <summary>网址打码（http / https 及其他「协议://」形式）：只保留「协议://主机」，用户名密码、端口、路径、查询参数、片段全部去掉；
    /// 没有主机的（如 file:///）写成「协议://…」。复制诊断里的任务、阶段、错误、最后动作、恢复策略和每条事件都经过这里</summary>
    public static string MaskUrls(string text)
    {
        if (string.IsNullOrEmpty(text)) return text ?? "";
        text = UrlRx.Replace(text, m => m.Groups[1].Value.ToLowerInvariant() + "://" + (m.Groups[2].Value.Length > 0 ? m.Groups[2].Value : "…"));
        text = MailtoRx.Replace(text, m => "mailto:…@" + m.Groups[1].Value);
        return BareUrlRx.Replace(text, BareHost);
    }

    /// <summary>浏览器目标只输出主机名（「浏览器 · example.com」）；找不到网址时原样返回（已打码的文本）</summary>
    public static string BrowserTargetText(string target)
    {
        var m = UrlRx.Match(target ?? "");
        if (!m.Success)
        {
            var b = BareUrlRx.Match(target ?? "");
            if (!b.Success) return target ?? "";
            return target!.StartsWith("浏览器", StringComparison.Ordinal) ? "浏览器 · " + BareHost(b) : MaskUrls(target);
        }
        var host = m.Groups[2].Value.Length > 0 ? m.Groups[2].Value : "（无主机）";
        return target!.StartsWith("浏览器", StringComparison.Ordinal) ? "浏览器 · " + host : UrlRx.Replace(target, mm => mm.Groups[2].Value.Length > 0 ? mm.Groups[2].Value : "…");
    }

    /// <summary>自检用：构造一个带网址的浏览器会话，返回整段复制诊断文本（任务、错误、最后动作、事件行都含网址）</summary>
    public static string DiagnosticsSelfTest()
    {
        var s = new VisualSession("selftest0001", "full", "failed", 7, "browser", "打开 https://user:pw@a.example.com:8443/secret/report?q=1 并导出", "", "导航",
            "selftest", "", "浏览器 · https://user:pw@a.example.com:8443/x?q=1", "browser", 3, 1, "navigate https://a.example.com/secret/p?q=1", "FAILED",
            "NAVIGATION_FAILED", "打开 https://shop.example.cn/cart?token=abc 超时", "", 0, 1, 1, 2, 3, 2, 2, "", "failed", "重新打开 https://a.example.com/secret", "");
        var ev = new VisualEvent(5, 2, "navigate", "acting", "failed", "访问 https://a.example.com:8443/secret/x?q=1 失败", "ai", "ai", "selftest", 7, "", "t1");
        return Diagnostics(s, new[] { ev }, null);
    }

    /// <summary>窗口标题打码：只保留长度信息</summary>
    public static string MaskedTitle(string title) => $"窗口标题已隐藏（{title.Length} 字）";

    public static string Fmt(double ts) => ts > 0 ? Local(ts).ToString("MM-dd HH:mm:ss") : "—";
}
