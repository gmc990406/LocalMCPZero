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
        operation?.Report("读取目录和任务来源，统计文件大小…");
        var result = await StorageService.CallAsync("list");
        TotalSize.Text = FormatBytes(result.GetProperty("bytes").GetInt64());
        var categories = result.GetProperty("categories");
        long Bytes(string key) => categories.GetProperty(key).GetInt64();
        KeptSize.Text = FormatBytes(Bytes("deliverables") + Bytes("backups"));
        TempSize.Text = FormatBytes(Bytes("temp") + Bytes("captures") + Bytes("logs"));
        RecycleSize.Text = FormatBytes(Bytes("recycle"));
        rows.Clear();
        foreach (var item in result.GetProperty("items").EnumerateArray()) rows.Add(new Row(item));
        ApplyFilter();
        int suggestions = rows.Count(r => r.Recommended);
        long reclaim = rows.Where(r => r.Recommended).Sum(r => r.Bytes);
        AdviceTitle.Text = suggestions == 0 ? "扫描完成 · 暂无建议清理项" : $"发现 {suggestions} 项可优先整理的临时产物";
        AdviceDetail.Text = suggestions == 0
            ? "正在使用、已保留及系统依赖都受到保护。可按类型筛选，手动标记不再需要的文件。"
            : $"预计可回收 {FormatBytes(reclaim)}。建议先选中临时目录、日志或缓存，批量移至回收区；成果、备份和使用中的任务保持不变。";
        Message.Text = $"共 {rows.Count} 项 · 支持复选框、Ctrl/Shift 多选和批量操作 · 所有清理均需预览确认";
        UpdateSelectionSummary();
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
            // Clicking a checkbox must never open Explorer.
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
        int success = 0; var errors = new List<string>();
        try
        {
            for (int i = 0; i < selected.Count; i++)
            {
                var row = selected[i];
                operation.Report($"处理 {i + 1}/{selected.Count} · {row.DisplayPath}", i * 100 / selected.Count);
                try { await StorageService.CallAsync("retain", new { id = row.Id, value }); success++; }
                catch (Exception ex) { errors.Add(row.DisplayPath + "：" + ex.Message); }
            }
            operation.Report("刷新资产清单…", 99);
            await LoadAsync();
            string summary = $"成功 {success} 项，跳过或失败 {errors.Count} 项";
            Message.Text = errors.Count > 0 ? summary + " · " + string.Join("；", errors.Take(3)) : summary;
            operation.Complete(Message.Text, errors.Count > 0);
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
        var approved = new List<(Row row, string token)>();
        var errors = new List<string>();
        long bytes = 0;
        try
        {
            for (int i = 0; i < selected.Count; i++)
            {
                var row = selected[i];
                operation.Report($"安全预览 {i + 1}/{selected.Count} · {row.DisplayPath}", i * 50 / selected.Count);
                try
                {
                    var preview = await StorageService.CallAsync("preview", new { id = row.Id, action });
                    approved.Add((row, preview.GetProperty("confirmation").GetString() ?? ""));
                    bytes += preview.GetProperty("bytes").GetInt64();
                }
                catch (Exception ex) { errors.Add(row.DisplayPath + "：" + ex.Message); }
            }
            // An outer directory already includes its selected descendants.
            // Execute it once rather than double-counting bytes and hitting stale previews.
            approved = approved.OrderBy(x => x.row.Path.Length)
                .Where(item => !approved.Any(parent => parent.row.Id != item.row.Id &&
                    item.row.Path.StartsWith(parent.row.Path.TrimEnd(System.IO.Path.DirectorySeparatorChar) +
                        System.IO.Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)))
                .ToList();
            bytes = approved.Sum(item => item.row.Bytes);
            if (approved.Count == 0)
            {
                Message.Text = "没有可执行的项目：" + string.Join("；", errors.Take(3));
                operation.Complete(Message.Text, true); return;
            }
            string warning = action == "purge"
                ? "此操作无法撤销！仅会清除已在 ZERO 回收区内的内容。"
                : action == "restore" ? "将文件恢复到原位置；若已有同名文件则跳过。" : "会先将文件移入 ZERO 回收区，暂不永久删除。";
            var result = MessageBox.Show(Window.GetWindow(this),
                $"{caption}：{approved.Count} 项 · {FormatBytes(bytes)}\n{warning}\n\n安全检查跳过 {errors.Count} 项。确认执行？",
                caption + " · 最终确认", MessageBoxButton.YesNo,
                action == "purge" ? MessageBoxImage.Warning : MessageBoxImage.Question);
            if (result != MessageBoxResult.Yes) { operation.Complete("用户取消，未修改文件"); return; }
            int completed = 0;
            for (int i = 0; i < approved.Count; i++)
            {
                var (row, token) = approved[i];
                operation.Pulse($"{caption} {i + 1}/{approved.Count} · {row.DisplayPath}（正在处理磁盘文件）");
                try { await StorageService.CallAsync("change", new { id = row.Id, action, confirmation = token }); completed++; }
                catch (Exception ex) { errors.Add(row.DisplayPath + "：" + ex.Message); }
                finally { operation.Report($"已处理 {i + 1}/{approved.Count} 项", 50 + (i + 1) * 48 / approved.Count); }
            }
            operation.Report("校验操作结果并刷新数据…", 99);
            await LoadAsync();
            string summary = $"{caption}：完成 {completed} 项，跳过/失败 {errors.Count} 项";
            Message.Text = errors.Count > 0 ? summary + " · " + string.Join("；", errors.Take(3)) : summary;
            operation.Complete(Message.Text, errors.Count > 0);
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
                (Category is "temp" or "captures" or "logs" || intermediate);
            Suggestion = IsRecycled ? "可恢复；确认不需要后再永久清除"
                : active ? "有活动任务占用 · 禁止清理"
                : ProtectedCategory ? "系统核心或运行依赖 · 永久保护"
                : retained ? "建议保留 · 若确认无用可先取消保留"
                : Recommended ? "推荐先移入回收区 · 可恢复"
                : CanClean ? "可清理 · 建议检查来源后归档"
                : "请先检查目录中受保护的子项";
        }
    }
}