using System;
using System.Collections.Generic;
using System.Linq;

namespace ZERO.Services;

/// <summary>
/// 托盘通知的去重与汇总（纯逻辑，便于测试）：
/// 1) 新进程：按 (PID, 进程启动时间) 识别，进程退出后从已知集合移除 —— PID 退出再出现、PID 被别的进程复用都能再次提醒；
///    同一进程名在 dedupeWindow 内只提醒一次，一轮里的多个新进程合并成一条。
/// 2) 视觉会话需要关注（等待用户 / 疑似失联 / 失败 / 已超时）：同一会话同一状态只提醒一次，状态变了才再提醒；
///    通知记住对应的会话 ID，点击时定位到该会话。
/// 托盘气泡（NotifyIcon.ShowBalloonTip）本身不激活任何窗口，不抢焦点。
/// </summary>
public sealed class VisionNotifier
{
    public sealed record Proc(int Pid, string Name, DateTime? Started);
    public sealed record Notice(string Title, string Text, string Kind, string? SessionId);

    readonly Dictionary<int, (string Name, DateTime? Started)> _known = new();
    readonly Dictionary<string, DateTime> _lastByName = new(StringComparer.OrdinalIgnoreCase);
    readonly Dictionary<string, string> _sessionState = new();
    bool _initialized;
    public TimeSpan DedupeWindow { get; init; } = TimeSpan.FromMinutes(10);
    public int KnownCount => _known.Count;

    static readonly HashSet<string> Attention = new() { "waiting_user", "suspected_disconnected", "failed", "abandoned" };

    /// <summary>传入本轮看到的有窗口进程；返回需要提醒的新进程（已按名称去重）</summary>
    public List<Proc> UpdateProcesses(IEnumerable<Proc> current, DateTime now)
    {
        var cur = current.GroupBy(p => p.Pid).Select(g => g.First()).ToList();
        // 已退出（或 PID 已被其他进程复用）的条目先移除，避免集合只增不减
        foreach (var pid in _known.Keys.ToList())
        {
            var c = cur.FirstOrDefault(p => p.Pid == pid);
            if (c == null || !Same(_known[pid], c)) _known.Remove(pid);
        }
        var added = new List<Proc>();
        foreach (var p in cur)
        {
            if (_known.ContainsKey(p.Pid)) continue;
            _known[p.Pid] = (p.Name, p.Started);
            if (_initialized) added.Add(p);
        }
        if (!_initialized) { _initialized = true; return new List<Proc>(); }
        var notify = new List<Proc>();
        foreach (var p in added)
        {
            if (_lastByName.TryGetValue(p.Name, out var last) && now - last < DedupeWindow) continue;
            if (notify.Any(n => string.Equals(n.Name, p.Name, StringComparison.OrdinalIgnoreCase))) continue;
            notify.Add(p);
        }
        foreach (var p in notify) _lastByName[p.Name] = now;
        foreach (var k in _lastByName.Where(kv => now - kv.Value > DedupeWindow + DedupeWindow).Select(kv => kv.Key).ToList()) _lastByName.Remove(k);
        return notify;
    }

    static bool Same((string Name, DateTime? Started) k, Proc p) =>
        string.Equals(k.Name, p.Name, StringComparison.OrdinalIgnoreCase) && (k.Started == null || p.Started == null || k.Started == p.Started);

    public static Notice? ProcessNotice(IReadOnlyList<Proc> added, bool observeAll)
    {
        if (added.Count == 0) return null;
        var names = string.Join("、", added.Take(3).Select(w => w.Name));
        return new Notice("ZERO · 新进程已发现",
            names + (added.Count > 3 ? $" 等 {added.Count} 个" : "") + (observeAll ? " 已自动加入 AI 观测范围" : " 点击此通知，在视觉工作台选择是否加入观测"),
            "process", null);
    }

    /// <summary>视觉会话需要用户关注时提醒（同一会话同一状态只提醒一次；多条合并，点击定位到第一条）</summary>
    public Notice? UpdateSessions(IEnumerable<(string Id, string Label, string State, string Goal)> sessions)
    {
        var fresh = new List<(string Id, string Label, string State, string Goal)>();
        var seen = new HashSet<string>();
        foreach (var s in sessions)
        {
            seen.Add(s.Id);
            _sessionState.TryGetValue(s.Id, out var prev);
            _sessionState[s.Id] = s.State;
            if (prev == s.State) continue;
            if (Attention.Contains(s.State) && prev != null) fresh.Add(s);
            else if (Attention.Contains(s.State) && prev == null && _sessionsInitialized) fresh.Add(s);
        }
        foreach (var k in _sessionState.Keys.Where(k => !seen.Contains(k)).ToList()) _sessionState.Remove(k);
        bool first = !_sessionsInitialized;
        _sessionsInitialized = true;
        if (first || fresh.Count == 0) return null;
        var f = fresh[0];
        string text = $"{f.Label}「{Trim(f.Goal, 30)}」{VisualSessionStore.StateText(f.State)}" + (fresh.Count > 1 ? $"，另有 {fresh.Count - 1} 个会话需要关注" : "") +
                      "。点击查看";
        return new Notice("ZERO · 视觉任务需要关注", text, "session", f.Id);
    }
    bool _sessionsInitialized;

    static string Trim(string s, int n) => s.Length <= n ? s : s[..n] + "…";
}
