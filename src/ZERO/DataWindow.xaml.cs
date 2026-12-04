using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using ZERO.Services;

namespace ZERO;

public partial class DataWindow : UserControl
{
    readonly List<Row> rows = new();
    bool busy;
    bool firstLoad = true;
    public bool IsLoading => busy;
    public DataWindow()
    {
        InitializeComponent();
        RootPath.Text = "统一根目录（固定）：" + StoragePaths.Root;
        Loaded += async (_, _) => { if (firstLoad) { firstLoad = false; await RefreshAsync(); } };
    }
    public static string FormatBytes(long bytes)
    {
        double value = bytes; string[] units = { "B", "KiB", "MiB", "GiB", "TiB" }; int index = 0;
        while (value >= 1024 && index < units.Length - 1) { value /= 1024; index++; }
        return value.ToString(index == 0 ? "0" : "0.0") + " " + units[index];
    }

    public async Task RefreshAsync()
    {
        if (busy) return;
        busy = true; RefreshButton.IsEnabled = false;
        var operation = OperationCenter.Begin("扫描 ZERO-Data 数据资产", "数据管理");
        try { await LoadAsync(operation); operation.Complete($"已扫描 {rows.Count} 项"); }
        catch (Exception ex) { Message.Text = ex.Message; operation.Complete(ex.Message, true); }
        finally { busy = false; RefreshButton.IsEnabled = true; }
    }

    async Task LoadAsync(OperationEntry? operation = null)
    {
        operation?.Report("单遍扫描目录与自动清理策略…");
        var result = await StorageService.CallAsync("list", new { limit = 500 });
        TotalSize.Text = FormatBytes(result.GetProperty("bytes").GetInt64());
        var categories = result.GetProperty("categories");
        long Bytes(string key) => categories.TryGetProperty(key, out var v) ? v.GetInt64() : 0;
        KeptSize.Text = FormatBytes(Bytes("deliverables") + Bytes("backups"));
        TempSize.Text = FormatBytes(Bytes("temp") + Bytes("cache") + Bytes("captures") + Bytes("logs"));
        RecycleSize.Text = FormatBytes(Bytes("recycle"));
        rows.Clear();
        foreach (var item in result.GetProperty("items").EnumerateArray()) rows.Add(new Row(item));
        ApplyPolicyUi(result);
        ApplyFilter();
        int totalItems = result.TryGetProperty("total_items", out var ti) ? ti.GetInt32() : rows.Count;
        int suggestions = rows.Count(r => r.Recommended);
        long reclaim = rows.Where(r => r.Recommended).Sum(r => r.Bytes);
        string lastGcInfo = FormatLastGc(result);
        AdviceTitle.Text = suggestions == 0
            ? $"后台自动清理{(AutoGcEnabled.IsChecked == true ? "已开启" : "已关闭")} · 暂无额外建议项"
            : $"发现 {suggestions} 项可整理临时产物（约 {FormatBytes(reclaim)}）";
        AdviceDetail.Text = lastGcInfo + " 正式成果、备份、系统依赖与运行中任务永久保护。";
        Message.Text = $"显示 {rows.Count} / 共 {totalItems} 项 · 单次批量处理已启用 · 双击打开所在位置";
        UpdateSelectionSummary();
    }

    void ApplyPolicyUi(JsonElement result)
    {
        if (!result.TryGetProperty("gc_policy", out var p) || p.ValueKind != JsonValueKind.Object) return;
        if (p.TryGetProperty("enabled", out var en) && en.ValueKind is JsonValueKind.True or JsonValueKind.False)
            AutoGcEnabled.IsChecked = en.GetBoolean();
        static string IntText(JsonElement obj, string key, int fallback) =>
            obj.TryGetProperty(key, out var v) && v.TryGetInt32(out int n) ? n.ToString() : fallback.ToString();
        GcTempDays.Text = IntText(p, "temp_days", 3);
        GcCapturesDays.Text = IntText(p, "captures_days", 7);
        GcLogsDays.Text = IntText(p, "logs_days", 7);
        GcRecycleDays.Text = IntText(p, "recycle_days", 7);
        GcWorktreeDays.Text = IntText(p, "worktree_days", 7);
        GcMemTrashDays.Text = IntText(p, "memory_trash_days", 14);
        GcEmptySessionHours.Text = IntText(p, "empty_session_hours", 24);
        GcOutputDays.Text = IntText(p, "output_days", 14);
        GcOutputKeep.Text = IntText(p, "output_keep_latest", 2);
    }

    static string FormatLastGc(JsonElement result)
    {
        if (!result.TryGetProperty("gc_last_run", out var last) || last.ValueKind != JsonValueKind.Object)
            return "尚未执行过自动清理（启动 2 分钟后将按策略自动运行，或点击右侧「一键智能清理」立即执行）。";
        double ts = last.TryGetProperty("ts", out var t) ? t.GetDouble() : 0;
        int count = last.TryGetProperty("total_count", out var c) ? c.GetInt32() : 0;
        long bytes = last.TryGetProperty("total_bytes", out var b) ? b.GetInt64() : 0;
        string when = ts > 0 ? DateTimeOffset.FromUnixTimeSeconds((long)ts).ToLocalTime().ToString("MM-dd HH:mm") : "刚刚";
        return $"上次清理：{when}，处理 {count} 项，释放 {FormatBytes(bytes)}。";
    }

    async void SavePolicy_Click(object sender, RoutedEventArgs e)
    {
        if (busy) return;
        int Parse(TextBox box, int fallback) => int.TryParse(box.Text.Trim(), out int v) && v >= 0 ? v : fallback;
        var policy = new
        {
            enabled = AutoGcEnabled.IsChecked == true,
            temp_days = Parse(GcTempDays, 3),
            captures_days = Parse(GcCapturesDays, 7),
            logs_days = Parse(GcLogsDays, 7),
            recycle_days = Parse(GcRecycleDays, 7),
            worktree_days = Parse(GcWorktreeDays, 7),
            memory_trash_days = Parse(GcMemTrashDays, 14),
            empty_session_hours = Parse(GcEmptySessionHours, 24),
            output_days = Parse(GcOutputDays, 14),
            output_keep_latest = Math.Max(1, Parse(GcOutputKeep, 2)),
        };
        busy = true; RefreshButton.IsEnabled = false;
        try
        {
            var res = await StorageService.CallAsync("gc_policy_set", new { policy });
            Message.Text = "自动清理策略已保存，后台定时器将按新规则生效。";
            ApplyPolicyUi(JsonDocument.Parse(JsonSerializer.Serialize(new { gc_policy = res.GetProperty("policy") })).RootElement);
        }
        catch (Exception ex) { Message.Text = "保存策略失败：" + ex.Message; }
        finally { busy = false; RefreshButton.IsEnabled = true; }
    }

    async void SmartGc_Click(object sender, RoutedEventArgs e)
    {
        if (busy) return;
        busy = true; RefreshButton.IsEnabled = false; SmartGcButton.IsEnabled = false;
        var operation = OperationCenter.Begin("一键智能清理", "数据管理");
        try
        {
            operation.Report("正在按当前策略预览可清理项…", 20);
            var preview = await StorageService.CallAsync("gc", new { dry_run = true });
            int totalCount = preview.GetProperty("total_count").GetInt32();
            long totalBytes = preview.GetProperty("total_bytes").GetInt64();
            if (totalCount == 0 && totalBytes == 0)
            {
                Message.Text = "当前没有达到过期条件的可清理垃圾。";
                operation.Complete("暂无可清理项");
                return;
            }
            var lines = new List<string>();
            if (preview.TryGetProperty("breakdown", out var bd))
            {
                var labels = new (string key, string name)[] {
                    ("empty_sessions", "过期空会话目录"),
                    ("temp_cache", "过期临时/缓存/构建"),
                    ("visual_captures", "过期/超限视觉截图"),
                    ("logs", "过期历史日志"),
                    ("worktrees", "已结束联调/测试 Worktree"),
                    ("output", "过期输出/旧版发布包"),
                    ("recycle", "过期回收区项目"),
                    ("memory_trash", "过期记忆回收站"),
                };
                foreach (var (k, name) in labels)
                {
                    if (!bd.TryGetProperty(k, out var item)) continue;
                    int c = item.GetProperty("count").GetInt32();
                    long b = item.GetProperty("bytes").GetInt64();
                    if (c > 0 || b > 0) lines.Add($"• {name}：{c} 项（{FormatBytes(b)}）");
                }
            }
            string detail = lines.Count > 0 ? string.Join("\n", lines) : $"共 {totalCount} 项";
            var confirm = MessageBox.Show(Window.GetWindow(this),
                $"按当前自动清理策略，预计清理 {totalCount} 项，释放 {FormatBytes(totalBytes)}：\n\n{detail}\n\n成果、备份、系统依赖与运行中任务不会被触碰。确认立即执行？",
                "一键智能清理 · 确认", MessageBoxButton.YesNo, MessageBoxImage.Question);
            if (confirm != MessageBoxResult.Yes) { operation.Complete("用户取消"); return; }
            operation.Pulse("正在执行智能清理…");
            var run = await StorageService.CallAsync("gc", new { dry_run = false });
            int doneCount = run.GetProperty("total_count").GetInt32();
            long doneBytes = run.GetProperty("total_bytes").GetInt64();
            operation.Report("刷新占用统计…", 90);
            await LoadAsync();
            Message.Text = $"智能清理完成：已处理 {doneCount} 项，释放 {FormatBytes(doneBytes)}。";
            operation.Complete(Message.Text);
        }
        catch (Exception ex) { Message.Text = ex.Message; operation.Complete(ex.Message, true); }
        finally { busy = false; RefreshButton.IsEnabled = true; SmartGcButton.IsEnabled = true; }
    }

    void ApplyFilter()
    {
        if (Items == null) return;
        string text = Filter?.Text?.Trim() ?? "";
        string category = (CategoryFilter?.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? "all";
        string status = (StateFilter?.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? "all";
        Items.ItemsSource = rows.Where(r =>
            (text.Length == 0 || (r.DisplayPath + r.Purpose + r.Source + r.Status + r.Suggestion).Contains(text, StringComparison.OrdinalIgnoreCase)) &&
            (category == "all" || r.Category == category || (category == "recycle" && r.IsRecycled) || (category == "system" && r.ProtectedCategory)) &&
            (status == "all" || status switch {
                "recommended" => r.Recommended,
                "cleanable" => r.CanClean,
                "protected" => r.IsProtected,
                "recycled" => r.IsRecycled,
                _ => true
            })
        ).ToList();
        UpdateSelectionSummary();
    }
    void UpdateSelectionSummary()
    {
        if (Items == null || SelectionSummary == null) return;
        var selected = SelectedRows();
        SelectionSummary.Text = $"已选 {selected.Count} 项 · {FormatBytes(selected.Sum(r => r.Bytes))}     当前显示 {Items.Items.Count} 项";
    }
    List<Row> SelectedRows() => rows.Where(r => r.Selected || (Items?.SelectedItems.Contains(r) ?? false)).ToList();

    async void Refresh_Click(object sender, RoutedEventArgs e) => await RefreshAsync();
    void Filter_Changed(object sender, TextChangedEventArgs e) => ApplyFilter();
    void FilterSelectionChanged(object sender, SelectionChangedEventArgs e) => ApplyFilter();
    void Check_Changed(object sender, RoutedEventArgs e) { if (SelectionSummary != null) UpdateSelectionSummary(); }
    void Items_SelectionChanged(object sender, SelectionChangedEventArgs e) => UpdateSelectionSummary();

    void SelectVisible_Click(object sender, RoutedEventArgs e)
    {
        foreach (var row in Items.ItemsSource?.Cast<Row>() ?? Enumerable.Empty<Row>()) row.Selected = true;
        UpdateSelectionSummary();
    }
    void ClearSelection_Click(object sender, RoutedEventArgs e)
    {
        foreach (var row in rows) row.Selected = false;
        Items.UnselectAll(); UpdateSelectionSummary();
    }
    void SelectRecommended_Click(object sender, RoutedEventArgs e)
    {
        foreach (var row in rows) row.Selected = row.Recommended;
        Items.UnselectAll();
        if (StateFilter != null) StateFilter.SelectedIndex = 1;
        ApplyFilter();
    }
    void OpenRoot_Click(object sender, RoutedEventArgs e) => StorageService.Open(StoragePaths.Root);
    void Item_Open(object sender, MouseButtonEventArgs e)
    {
        if (e.OriginalSource is DependencyObject d)
        {
            while (d != null)
            {
                if (d is CheckBox) return;
                d = System.Windows.Media.VisualTreeHelper.GetParent(d);
            }
        }
        if (Items.SelectedItem is Row row) StorageService.Open(row.Path);
    }
    async void RetireLegacy_Click(object sender, RoutedEventArgs e)
    {
        if (busy) return;
        busy = true; RefreshButton.IsEnabled = false;
        var operation = OperationCenter.Begin("归档旧运行数据", "数据管理");
        try
        {
            operation.Report("确认旧目录不被进程使用；仅归档，不永久删除");
            string result = await Task.Run(StoragePaths.RetireLegacy);
            operation.Report("重新统计统一存储目录…", 85);
            await LoadAsync();
            Message.Text = result; operation.Complete(result);
        }
        catch (Exception ex) { Message.Text = ex.Message; operation.Complete(ex.Message, true); }
        finally { busy = false; RefreshButton.IsEnabled = true; }
    }
    async void Retain_Click(object sender, RoutedEventArgs e) => await BatchRetain(true);
    async void Disposable_Click(object sender, RoutedEventArgs e) => await BatchRetain(false);
    async Task BatchRetain(bool value)
    {
        if (busy) return;
        var selected = SelectedRows().Where(r => !r.IsRecycled).ToList();
        if (selected.Count == 0) { Message.Text = "请先勾选需要操作的项目。"; return; }
        if (!value && MessageBox.Show(Window.GetWindow(this),
                $"即将把 {selected.Count} 项标记为“可清理”。\n标记不会删除文件，后续移动到回收区仍需确认。\n\n系统依赖和受保护目录会自动跳过。",
                "批量修改保留策略", MessageBoxButton.YesNo, MessageBoxImage.Question) != MessageBoxResult.Yes) return;
        busy = true; RefreshButton.IsEnabled = false;
        var operation = OperationCenter.Begin(value ? "批量保留产物" : "批量标记可清理", "数据管理");
        try
        {
            operation.Report($"正在一次性更新 {selected.Count} 项保留策略…", 40);
            var res = await StorageService.CallAsync("batch_retain", new { ids = selected.Select(r => r.Id).ToArray(), value });
            int success = res.GetProperty("success").GetInt32();
            int errCount = res.GetProperty("errors").GetArrayLength();
            operation.Report("刷新资产清单…", 90);
            await LoadAsync();
            string summary = $"成功 {success} 项，跳过或失败 {errCount} 项";
            Message.Text = summary;
            operation.Complete(summary, errCount > 0);
        }
        catch (Exception ex) { Message.Text = ex.Message; operation.Complete(ex.Message, true); }
        finally { busy = false; RefreshButton.IsEnabled = true; }
    }

    async void Recycle_Click(object sender, RoutedEventArgs e) => await BatchChange("recycle");
    async void Restore_Click(object sender, RoutedEventArgs e) => await BatchChange("restore");
    async void Purge_Click(object sender, RoutedEventArgs e) => await BatchChange("purge");
    async Task BatchChange(string action)
    {
        if (busy) return;
        var selected = SelectedRows().Where(r => action == "recycle" ? !r.IsRecycled : r.IsRecycled).ToList();
        if (selected.Count == 0) { Message.Text = "请先勾选符合条件的项目（永久清除只能用于回收区）。"; return; }
        busy = true; RefreshButton.IsEnabled = false;
        string caption = action switch { "purge" => "永久清除", "restore" => "批量恢复", _ => "批量移入回收区" };
        var operation = OperationCenter.Begin(caption, "数据管理");
        try
        {
            operation.Report($"单次批量安全预览 {selected.Count} 项…", 25);
            var preview = await StorageService.CallAsync("batch_preview", new { ids = selected.Select(r => r.Id).ToArray(), action });
            var approved = new List<object>();
            foreach (var item in preview.GetProperty("approved").EnumerateArray())
            {
                approved.Add(new { id = item.GetProperty("id").GetString() ?? "", confirmation = item.GetProperty("confirmation").GetString() ?? "" });
            }
            int skipCount = preview.GetProperty("errors").GetArrayLength();
            long bytes = preview.GetProperty("bytes").GetInt64();
            if (approved.Count == 0)
            {
                string firstErr = skipCount > 0 ? preview.GetProperty("errors")[0].GetProperty("error").GetString() ?? "" : "";
                Message.Text = "没有可执行的项目" + (firstErr.Length > 0 ? "：" + firstErr : "");
                operation.Complete(Message.Text, true); return;
            }
            string warning = action == "purge"
                ? "此操作无法撤销！仅会清除已在 ZERO 回收区内的内容。"
                : action == "restore" ? "将文件恢复到原位置；若已有同名文件则跳过。" : "会先将文件移入 ZERO 回收区，暂不永久删除。";
            var result = MessageBox.Show(Window.GetWindow(this),
                $"{caption}：{approved.Count} 项 · {FormatBytes(bytes)}\n{warning}\n\n安全检查跳过 {skipCount} 项。确认执行？",
                caption + " · 最终确认", MessageBoxButton.YesNo,
                action == "purge" ? MessageBoxImage.Warning : MessageBoxImage.Question);
            if (result != MessageBoxResult.Yes) { operation.Complete("用户取消，未修改文件"); return; }
            operation.Pulse($"正在批量执行 {caption}（{approved.Count} 项）…");
            var exec = await StorageService.CallAsync("batch_change", new { entries = approved, action });
            int completed = exec.GetProperty("completed").GetInt32();
            int execErrors = exec.GetProperty("errors").GetArrayLength();
            operation.Report("校验操作结果并刷新数据…", 95);
            await LoadAsync();
            string summary = $"{caption}：完成 {completed} 项，跳过/失败 {skipCount + execErrors} 项";
            Message.Text = summary;
            operation.Complete(summary, (skipCount + execErrors) > 0);
        }
        catch (Exception ex) { Message.Text = ex.Message; operation.Complete(ex.Message, true); }
        finally { busy = false; RefreshButton.IsEnabled = true; }
    }

    public sealed class Row : INotifyPropertyChanged
    {
        bool selected;
        public bool Selected { get => selected; set { selected = value; PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(Selected))); } }
        public event PropertyChangedEventHandler? PropertyChanged;
        public string Id { get; }
        public string Path { get; }
        public string DisplayPath { get; }
        public string Purpose { get; }
        public string Source { get; }
        public string Size { get; }
        public long Bytes { get; }
        public string Status { get; }
        public string Category { get; }
        public bool CanClean { get; }
        public bool IsRecycled { get; }
        public bool ProtectedCategory { get; }
        public bool IsProtected { get; }
        public bool Recommended { get; }
        public string Suggestion { get; }
        public Row(JsonElement item)
        {
            string Text(string key) => item.TryGetProperty(key, out var value) ? value.ToString() : "";
            bool Bool(string key) => item.TryGetProperty(key, out var value) && value.ValueKind == JsonValueKind.True;
            Id = Text("id");
            IsRecycled = Text("state") == "recycled";
            Path = IsRecycled ? System.IO.Path.Combine(Text("trash"), "payload") : Text("path");
            DisplayPath = Text("display_path");
            Purpose = Text("purpose");
            Source = string.Join(" / ", new[] { Text("owner"), Text("task") }.Where(x => x.Length > 0));
            Bytes = item.GetProperty("bytes").GetInt64(); Size = FormatBytes(Bytes);
            Category = Text("category");
            CanClean = Bool("can_clean");
            ProtectedCategory = Category is "system" or "runtime" or "tools";
            bool active = Bool("active"), retained = item.GetProperty("retained").GetInt32() != 0;
            IsProtected = ProtectedCategory || active || retained;
            Status = IsRecycled ? "回收区" : active ? "使用中" : retained ? "已保留" : "可清理";
            var pathParts = DisplayPath.Replace('\\', '/').Split('/');
            bool intermediate = pathParts.Any(part =>
                part.Equals("temp", StringComparison.OrdinalIgnoreCase) ||
                part.Equals("cache", StringComparison.OrdinalIgnoreCase) ||
                part.Equals("build", StringComparison.OrdinalIgnoreCase));
            Recommended = !IsRecycled && CanClean &&
                (Category is "temp" or "cache" or "captures" or "logs" || intermediate);
            Suggestion = IsRecycled ? "可恢复；超期后自动永久清除"
                : active ? "有活动任务占用 · 禁止清理"
                : ProtectedCategory ? "系统核心或运行依赖 · 永久保护"
                : retained ? "已保留 · 若确认无用可先取消保留"
                : Recommended ? "后台自动清理范围 · 也可立即回收"
                : CanClean ? "可清理 · 建议检查来源后归档"
                : "请先检查目录中受保护的子项";
        }
    }
}
