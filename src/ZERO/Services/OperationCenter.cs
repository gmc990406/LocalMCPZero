using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Runtime.CompilerServices;
using System.Windows;
using System.Windows.Threading;

namespace ZERO.Services;

/// <summary>Unified in-app activity feed for local maintenance and MCP governance tasks.
/// UI updates are dispatched to WPF; completed entries are bounded in memory.</summary>
public sealed class OperationEntry : INotifyPropertyChanged
{
    string _detail = "等待开始";
    string _state = "执行中";
    int _progress;
    bool _active = true;
    bool _indeterminate = true;
    public string Id { get; init; } = Guid.NewGuid().ToString("N");
    public string Title { get; init; } = "";
    public string Origin { get; init; } = "ZERO";
    public DateTime Started { get; init; } = DateTime.Now;
    public string TimeText => Started.ToString("HH:mm:ss");
    public string Detail { get => _detail; private set { _detail = value; OnChanged(); } }
    public string State { get => _state; private set { _state = value; OnChanged(); } }
    public int Progress { get => _progress; private set { _progress = Math.Clamp(value, 0, 100); OnChanged(); OnChanged(nameof(ProgressLabel)); } }
    public string ProgressLabel => _indeterminate ? "进行中" : Progress + "%";
    public bool Indeterminate { get => _indeterminate; private set { _indeterminate = value; OnChanged(); OnChanged(nameof(ProgressLabel)); } }
    public bool Active { get => _active; private set { _active = value; OnChanged(); } }
    public event PropertyChangedEventHandler? PropertyChanged;
    void OnChanged([CallerMemberName] string? name = null) => PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(name));

    public void Report(string detail, int? percent = null)
    {
        Dispatch(() =>
        {
            Detail = detail;
            if (percent.HasValue) { Indeterminate = false; Progress = percent.Value; }
        });
    }
    public void Pulse(string detail)
    {
        Dispatch(() => { Detail = detail; Indeterminate = true; });
    }
    public void Complete(string detail = "已完成", bool failed = false)
    {
        Dispatch(() => { Detail = detail; Indeterminate = false; Progress = failed ? Progress : 100; State = failed ? "失败" : "已完成"; Active = false; });
    }
    internal void Sync(string detail, string state)
    {
        Dispatch(() =>
        {
            Detail = detail; State = state;
            Active = state is "运行中" or "排队中" or "待验收";
            if (!Active) { Indeterminate = false; Progress = state == "已完成" ? 100 : Progress; }
        });
    }
    static void Dispatch(Action work)
    {
        var d = Application.Current?.Dispatcher;
        if (d == null || d.CheckAccess()) work();
        else d.BeginInvoke(work, DispatcherPriority.Background);
    }
}

public static class OperationCenter
{
    public static ObservableCollection<OperationEntry> Entries { get; } = new();
    static readonly Dictionary<string, OperationEntry> Remote = new(StringComparer.Ordinal);
    static readonly Dictionary<string, OperationEntry> Runtime = new(StringComparer.Ordinal);
    public static OperationEntry Begin(string title, string origin = "ZERO")
    {
        var entry = new OperationEntry { Title = title, Origin = origin };
        Add(entry);
        return entry;
    }
    static void Add(OperationEntry entry)
    {
        var d = Application.Current?.Dispatcher;
        void Apply()
        {
            Entries.Insert(0, entry);
            while (Entries.Count > 28)
            {
                var old = Entries.LastOrDefault(x => !x.Active) ?? Entries.Last();
                Entries.Remove(old);
                Remote.Remove(old.Id);
                Runtime.Remove(old.Id);
            }
        }
        if (d == null || d.CheckAccess()) Apply();
        else d.BeginInvoke((Action)Apply, DispatcherPriority.Background);
    }
    public sealed record RuntimeCall(string Id, string Tool, string Pool, double StartedAt);
    public static IReadOnlyList<RuntimeCall> ReadRuntimeCalls()
    {
        string path = Path.Combine(StoragePaths.Root, "runtime", "mcp-activity.json");
        try
        {
            if (!File.Exists(path)) return Array.Empty<RuntimeCall>();
            using var json = JsonDocument.Parse(File.ReadAllText(path));
            var doc = json.RootElement;
            int pid = doc.GetProperty("pid").GetInt32();
            // A stale file from a previous ZERO instance is not an active task.
            using var process = Process.GetProcessById(pid);
            if (process.HasExited) return Array.Empty<RuntimeCall>();
            var calls = new List<RuntimeCall>();
            foreach (var call in doc.GetProperty("calls").EnumerateArray())
            {
                if (call.TryGetProperty("pid", out var jobPid))
                {
                    try
                    {
                        using var job = Process.GetProcessById(jobPid.GetInt32());
                        if (job.HasExited) continue;
                    }
                    catch (ArgumentException) { continue; }
                }
                calls.Add(new RuntimeCall(pid + ":" + call.GetProperty("id").GetString(),
                    call.GetProperty("tool").GetString() ?? "MCP 工具",
                    call.GetProperty("pool").GetString() ?? "",
                    call.GetProperty("started_at").GetDouble()));
            }
            return calls;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or JsonException or ArgumentException or InvalidOperationException)
        { return Array.Empty<RuntimeCall>(); }
    }
    public static void SyncRuntime(IReadOnlyList<RuntimeCall> calls)
    {
        var ids = new HashSet<string>(StringComparer.Ordinal);
        foreach (var call in calls.Take(16))
        {
            var key = "runtime:" + call.Id;
            ids.Add(key);
            if (!Runtime.TryGetValue(key, out var entry))
            {
                string title = call.Tool switch
                {
                    "run_command" => "MCP · 执行命令",
                    "start_job" => "MCP · 启动后台任务",
                    "search_files" => "MCP · 检索文件",
                    "ui_action" => "MCP · 界面操作",
                    "ui_record" => "MCP · 录制界面",
                    "browser_action" => "MCP · 浏览器操作",
                    _ => "MCP · " + call.Tool
                };
                entry = new OperationEntry { Id = key, Title = title, Origin = "MCP · " + call.Pool };
                Runtime[key] = entry;
                Add(entry);
            }
            var elapsed = Math.Max(0, (int)(DateTimeOffset.UtcNow.ToUnixTimeSeconds() - call.StartedAt));
            entry.Sync($"执行中 · 已运行 {elapsed} 秒（工具调用未提供可计算的百分比）", "运行中");
        }
        foreach (var kv in Runtime.ToList())
            if (!ids.Contains(kv.Key) && kv.Value.Active)
                kv.Value.Sync("调用已经结束，成败请查看 MCP 历史记录", "已结束");
    }

    public static void SyncGovernance(IReadOnlyList<GovTask> tasks)
    {
        foreach (var task in tasks.Where(t => t.State is "running" or "leased" or "queued" or "review_required").Take(12))
        {
            string key = "gov:" + task.Id;
            if (!Remote.TryGetValue(key, out var entry))
            {
                entry = new OperationEntry { Id = key, Title = task.Title, Origin = "MCP", Started = task.Created };
                Remote[key] = entry;
                Add(entry);
            }
            var state = task.State switch { "running" or "leased" => "运行中", "queued" => "排队中", _ => "待验收" };
            entry.Sync(string.IsNullOrWhiteSpace(task.Phase) ? $"任务 {task.Id} · {task.ActivityCalls} 次调用" : $"阶段：{task.Phase} · {task.ActivityCalls} 次调用", state);
        }
        var liveIds = tasks.Select(t => "gov:" + t.Id).ToHashSet(StringComparer.Ordinal);
        foreach (var kv in Remote.ToList())
            if (!liveIds.Contains(kv.Key) && kv.Value.Active)
                kv.Value.Sync("当前不再处于活动队列，可到治理中心查看详细结果", "已结束");
    }
}
