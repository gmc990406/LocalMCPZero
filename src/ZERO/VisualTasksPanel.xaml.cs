using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using ZERO.Services;
using VS = ZERO.Services.VisualSessionStore;

namespace ZERO;

/// <summary>
/// 视觉工作台 ·「AI 视觉任务」：多个 AI 的视觉会话一览（状态图标 + 文字）、详情（缩略图、元素路径、时间线、验证、恢复）、
/// 用户暂停 / 继续 / 取消 / 复制诊断。所有数据库读取都在后台线程（带 CancellationToken），列表虚拟化。
/// 关闭窗口不会结束任何任务；MCP 服务心跳过期时显示「未知 / 等待重接」而不是猜测状态。
/// </summary>
public partial class VisualTasksPanel : UserControl
{
    public sealed class Row
    {
        public VS.VisualSession S { get; init; } = null!;
        public string Id => S.Id;
        public string Glyph { get; init; } = "";
        public string StateText { get; init; } = "";
        public Brush StateFg { get; init; } = Brushes.Black;
        public Brush StateBg { get; init; } = Brushes.Transparent;
        public string Title { get; init; } = "";
        public string Meta1 { get; init; } = "";
        public string Meta2 { get; init; } = "";
        public string ErrorLine { get; init; } = "";
        public Visibility ErrorVisibility => ErrorLine.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        public bool Unknown { get; init; }
    }

    readonly DispatcherTimer _timer = new() { Interval = TimeSpan.FromSeconds(2) };
    CancellationTokenSource? _loadCts, _detailCts;
    Func<string> _mode = () => "restricted";
    string _filter = "open";
    string? _selectId, _pendingSelect;
    VS.Snapshot? _snap;
    VS.VisualSession? _detail;
    List<VS.VisualEvent> _events = new();
    VS.VisualObservation? _obs;
    bool _loading;
    int _pendingMiss;
    readonly Stopwatch _sw = new();

    /// <summary>最近一次刷新（供视觉工作台「系统健康」页和测试导出使用）</summary>
    public VS.Snapshot? LastSnapshot => _snap;
    public event Action<VS.Snapshot>? Refreshed;
    public double MaxUiBlockMs { get; private set; }
    public int RefreshCount { get; private set; }

    public VisualTasksPanel()
    {
        InitializeComponent();
        _timer.Tick += (_, _) => { if (IsVisible) _ = RefreshAsync(); };
        Loaded += (_, _) => { _timer.Start(); _ = RefreshAsync(); };
        Unloaded += (_, _) => { _timer.Stop(); _loadCts?.Cancel(); _detailCts?.Cancel(); };
        IsVisibleChanged += (_, _) => { if (IsVisible && IsLoaded) _ = RefreshAsync(); };
        UpdateButtons();
    }

    public void SetModeProvider(Func<string> mode) => _mode = mode;

    public void ApplySizeTier(double listCol, double gap, double shotMin)
    {
        ListCol.Width = new GridLength(listCol + 60);
        ListGap.Width = new GridLength(gap);
        ThumbCol.Width = new GridLength(shotMin < 320 ? 200 : shotMin < 400 ? 240 : 300);
    }

    /// <summary>托盘通知点击 / 测试：定位到指定会话（切到「全部」过滤，确保能看到已结束的会话）</summary>
    public void SelectSession(string sid)
    {
        _pendingSelect = sid; _pendingMiss = 0;
        if (_snap != null) ApplyList();
        _ = RefreshAsync();
    }

    public void SetFilter(string f)
    {
        _filter = f;
        foreach (RadioButton rb in FilterBar.Children) rb.IsChecked = (string)rb.Tag == f;
    }

    void Filter_Click(object s, RoutedEventArgs e) { _filter = (string)((RadioButton)s).Tag; ApplyList(); }

    bool Visible(VS.VisualSession s) => _filter switch
    {
        "attention" => s.State is "waiting_user" or "paused" or "suspected_disconnected" or "recovering" or "failed" or "abandoned",
        "open" => !s.IsTerminal,
        _ => true,
    };

    // ====================== 刷新（后台读取，UI 线程只做绑定） ======================
    public async Task RefreshAsync()
    {
        if (_loading) return;
        _loading = true;
        _loadCts?.Cancel();
        var cts = _loadCts = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        try
        {
            var snap = await VS.LoadAsync(_mode(), 500, cts.Token);
            if (cts.IsCancellationRequested) return;
            _sw.Restart();
            _snap = snap;
            ApplySnapshot();
            RefreshCount++;
            MaxUiBlockMs = Math.Max(MaxUiBlockMs, _sw.Elapsed.TotalMilliseconds);
            Refreshed?.Invoke(snap);
        }
        catch (OperationCanceledException) { }
        catch (Exception ex)
        {
            AppLog.Error("视觉任务刷新", ex);
            ShowBanner("读取视觉任务失败：" + ex.Message + "（显示的是上一次读取到的状态）", warn: true);
        }
        finally { _loading = false; }
    }

    bool ServiceUp => _snap?.Health is { Fresh: true };

    void ApplySnapshot()
    {
        var s = _snap!;
        var st = s.Stats;
        StatRunning.Text = $"▶ 运行 {st.Running}";
        StatObserving.Text = $"◉ 观察 {st.Observing}";
        StatWaiting.Text = $"⏸ 等待 {st.Waiting}";
        StatRecovering.Text = $"↻ 恢复 {st.Recovering}";
        StatLost.Text = $"⚠ 疑似失联 {st.Disconnected}";
        StatDone.Text = $"✔ 完成 {st.Completed}";
        StatRuntime.Text = s.Health is { Fresh: true } h
            ? $"Helper {h.Helpers} · 浏览器实例 {h.Browsers} · MCP 正常（{h.AgeSeconds:0} 秒前心跳）"
            : s.Health is { } old ? $"Helper — · 浏览器实例 — · MCP 未知 / 等待重接（最后心跳 {VS.Fmt(old.Ts)}）"
            : "Helper — · 浏览器实例 — · MCP 未知 / 等待重接（没有心跳）";
        StatLost.Foreground = (Brush)FindResource(st.Disconnected > 0 ? "Orange" : "TextPrimary");
        StatRuntime.Foreground = (Brush)FindResource(ServiceUp ? "TextPrimary" : "Orange");

        if (s.Error != null) ShowBanner(s.Error, warn: true);
        else if (s.Stopped) ShowBanner("⛔ 紧急停止生效中：所有进行中的视觉任务已暂停，AI 不能继续操作。解除紧急停止后，需要在这里逐个「继续」。", warn: true);
        else if (!s.Enabled) ShowBanner("视觉会话功能已关闭（visual_sessions.enabled = 0）：AI 走旧的界面操作流程，这里只显示历史记录。", warn: false);
        else if (!ServiceUp) ShowBanner("未知 / 等待重接：ZERO 的 MCP 服务当前没有心跳（可能已停止或正在重启）。下面是最后一次记录的状态，不代表任务已完成；服务恢复后会自动刷新。", warn: true);
        else Banner.Visibility = Visibility.Collapsed;
        ApplyList();
    }

    void ShowBanner(string text, bool warn)
    {
        BannerText.Text = text;
        Banner.Background = new SolidColorBrush(warn ? Color.FromRgb(0xFF, 0xF4, 0xE5) : Color.FromRgb(0xEF, 0xF3, 0xFA));
        Banner.Visibility = Visibility.Visible;
    }

    void ApplyList()
    {
        if (_snap == null) return;
        var rows = _snap.Sessions.Where(Visible).Select(MakeRow).ToList();
        var keep = _pendingSelect ?? _selectId ?? (SessionList.SelectedItem as Row)?.Id;
        SessionList.ItemsSource = rows;
        var sel = rows.FirstOrDefault(r => r.Id == keep);
        if (sel == null && _pendingSelect != null)
        {
            // 要定位的会话不在当前过滤条件里：切到「全部」再找；数据库里也没有就放弃定位
            if (_filter != "all" && _snap.Sessions.Any(x => x.Id == _pendingSelect)) { SetFilter("all"); ApplyList(); return; }
            if (++_pendingMiss >= 3) { _pendingSelect = null; _pendingMiss = 0; }
        }
        if (sel == null) sel = rows.FirstOrDefault();
        SessionList.SelectedItem = sel;
        if (sel != null && sel.Id == _pendingSelect) { SessionList.ScrollIntoView(sel); _pendingSelect = null; }
        int open = _snap.Sessions.Count(x => !x.IsTerminal);
        CountText.Text = $"显示 {rows.Count} 条 · 未结束 {open} 条 · 共 {_snap.Stats.Total} 条（24 小时内）· 每 2 秒自动刷新";
        EmptyHint.Text = _snap.Sessions.Count == 0 ? "还没有 AI 视觉任务。\nAI 调用 visual_start 后会出现在这里。" : "当前过滤条件下没有任务";
        EmptyHint.Visibility = rows.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        if (sel == null) ShowDetail(null);
        else if (_detail == null || _detail.Id != sel.Id || _detail.Revision != sel.S.Revision) ShowDetail(sel);
        else UpdateHeader(sel);
    }

    static double Now => DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;

    static string Ago(double ts)
    {
        if (ts <= 0) return "—";
        var sec = Math.Max(0, Now - ts);
        return sec < 60 ? $"{sec:0} 秒前" : sec < 3600 ? $"{sec / 60:0} 分钟前" : sec < 86400 ? $"{sec / 3600:0.#} 小时前" : VS.Fmt(ts);
    }

    /// <summary>界面上显示的状态：服务心跳过期时，未结束的会话一律显示「未知 / 等待重接」（附上次已知状态），绝不显示成完成</summary>
    public (string Glyph, string Text, string Color, bool Unknown) Display(VS.VisualSession s)
    {
        if (s.IsTerminal) return (VS.StateGlyph(s.State), VS.StateText(s.State), s.State == "completed" ? "Green" : s.State == "cancelled" ? "Gray" : "Red", false);
        if (!ServiceUp) return ("?", "未知 / 等待重接", "Orange", true);
        return s.State switch
        {
            "suspected_disconnected" => (VS.StateGlyph(s.State), "疑似失联", "Orange", true),
            "waiting_user" or "paused" => (VS.StateGlyph(s.State), VS.StateText(s.State), "Orange", false),
            "recovering" => (VS.StateGlyph(s.State), VS.StateText(s.State), "Orange", false),
            _ => (VS.StateGlyph(s.State), VS.StateText(s.State), "Accent", false),
        };
    }

    Row MakeRow(VS.VisualSession s)
    {
        var d = Display(s);
        var fg = (Brush)FindResource(d.Color);
        var bg = fg is SolidColorBrush sc ? new SolidColorBrush(Color.FromArgb(0x22, sc.Color.R, sc.Color.G, sc.Color.B)) : Brushes.Transparent;
        var fresh = VS.Freshness(s, _snap!.ActiveSeconds, _snap.IdleSeconds);
        string last = s.IsTerminal ? $"结束 {VS.Fmt(s.FinishedAt)}"
                    : d.Unknown ? $"最后活动 {VS.Fmt(s.LastContact)}（{Ago(s.LastContact)}）· 当前状态未知" + (ServiceUp ? "" : $" · 上次已知：{VS.StateText(s.State)}")
                    : $"最后活动 {Ago(s.LastContact)} · {fresh.Text}";
        string queue = s.QueueSeconds >= 0.5 ? $" · 排队 {s.QueueSeconds:0.#} 秒" : "";
        return new Row
        {
            S = s, Glyph = d.Glyph, StateText = d.Text, StateFg = fg, StateBg = bg, Unknown = d.Unknown,
            Title = $"{s.Label} · {(s.Goal.Length > 0 ? s.Goal : "（未填写任务）")}",
            Meta1 = $"{s.Who} · {(s.Target.Length > 0 ? s.Target : "目标未确定")}" + (s.Phase.Length > 0 ? $" · 阶段：{s.Phase}" : ""),
            Meta2 = $"{last} · 操作 {s.OpCount} 次{queue} · 开始 {VS.Fmt(s.StartedAt > 0 ? s.StartedAt : s.CreatedAt)}",
            ErrorLine = s.LastErrorCode.Length > 0 && !(s.State == "completed") ? $"✖ {s.LastErrorCode}" + (s.LastError.Length > 0 ? "：" + s.LastError : "") : "",
        };
    }

    // ====================== 详情 ======================
    void SessionList_SelectionChanged(object s, SelectionChangedEventArgs e)
    {
        if (SessionList.SelectedItem is Row r) { _selectId = r.Id; if (_detail?.Id != r.Id) ShowDetail(r); }
    }

    void UpdateHeader(Row? r)
    {
        if (r == null)
        {
            DetailState.Text = "—"; DetailTitle.Text = "选择左侧的视觉任务"; DetailMeta.Text = "这里显示 AI 正在看哪个窗口、做到哪一步、最近的截图和每一次状态变化。";
            DetailState.Foreground = (Brush)FindResource("TextPrimary"); DetailStateBox.Background = new SolidColorBrush(Color.FromRgb(0xF2, 0xF3, 0xF7));
            return;
        }
        var s = r.S;
        DetailState.Text = $"{r.Glyph} {r.StateText}";
        DetailState.Foreground = r.StateFg; DetailStateBox.Background = r.StateBg;
        DetailTitle.Text = $"{s.Label} · {(s.Goal.Length > 0 ? s.Goal : "（未填写任务）")}";
        DetailMeta.Text = $"{s.Who} · {(s.Target.Length > 0 ? s.Target : "目标未确定")} · 类型 {s.Kind} · revision {s.Revision}" +
                          (r.Unknown ? $" · 最后活动 {VS.Fmt(s.LastContact)}（{Ago(s.LastContact)}），当前状态未知" : "");
    }

    void ShowDetail(Row? r)
    {
        _detailCts?.Cancel();
        _detail = r?.S;
        UpdateHeader(r);
        UpdateButtons();
        Fields.Children.Clear(); Fields.RowDefinitions.Clear();
        Thumb.Source = null; ThumbHint.Text = ""; ThumbMeta.Text = "";
        _events = new(); _obs = null;
        if (r == null) { Timeline.ItemsSource = null; return; }
        var s = r.S;
        Field("任务", s.Goal.Length > 0 ? s.Goal : "—");
        Field("目标", s.Target.Length > 0 ? s.Target : "—");
        Field("当前阶段", s.Phase.Length > 0 ? s.Phase : "—");
        Field("最后活动", $"{VS.Fmt(s.LastContact)}（{Ago(s.LastContact)}）" + (r.Unknown ? " · 当前状态未知" : ""));
        if (s.WaitReason.Length > 0) Field("等待原因", WaitText(s.WaitReason));
        Field("排队等待", s.QueueSeconds > 0 ? $"{s.QueueSeconds:0.#} 秒" : "无");
        Field("操作次数", $"{s.OpCount} 次 · 重试 {s.RetryCount} 次");
        Field("开始 / 结束", $"{VS.Fmt(s.StartedAt > 0 ? s.StartedAt : s.CreatedAt)} → {(s.FinishedAt > 0 ? VS.Fmt(s.FinishedAt) : "未结束")}");
        Field("最近动作 / 验证", s.LastAction.Length > 0 ? $"{s.LastAction} → {Code(s.LastResultCode)}" : "还没有执行动作");
        if (s.LastErrorCode.Length > 0) Field("错误", $"{s.LastErrorCode}{(s.LastError.Length > 0 ? "：" + s.LastError : "")}", "Red");
        if (s.RecoveryStrategy.Length > 0 || s.State == "recovering") Field("恢复", (s.RecoveryStrategy.Length > 0 ? s.RecoveryStrategy : "等待 AI 重新观察") + $" · 已重试 {s.RetryCount} 次（有副作用的动作不会自动重放）");
        if (s.Summary.Length > 0) Field("总结 / 证据", s.Summary);
        if (s.TaskId.Length > 0) Field("关联治理任务", s.TaskId);
        Timeline.ItemsSource = new[] { new { Line = "正在读取时间线…" } };
        ThumbHint.Text = "正在读取最近一次观察…";
        _ = LoadDetailAsync(s);
    }

    static string Code(string c) => c switch { "" => "—", "OK" => "OK（已验证）", _ => c };
    static string WaitText(string w) => w switch
    {
        "user_pause" => "用户在 ZERO 中暂停", "EMERGENCY_STOP" => "紧急停止", _ when w.StartsWith("ai_pause") => "AI 主动暂停：" + w[8..].TrimStart(':', ' '),
        _ => w,
    };

    void Field(string label, string value, string? color = null)
    {
        int row = Fields.RowDefinitions.Count;
        Fields.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        var l = new TextBlock { Text = label, Style = (Style)FindResource("FieldLabel") };
        var v = new TextBlock { Text = value, Style = (Style)FindResource("FieldValue") };
        if (color != null) v.Foreground = (Brush)FindResource(color);
        Grid.SetRow(l, row); Grid.SetRow(v, row); Grid.SetColumn(v, 1);
        Fields.Children.Add(l); Fields.Children.Add(v);
    }

    async Task LoadDetailAsync(VS.VisualSession s)
    {
        var cts = _detailCts = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        try
        {
            var evTask = VS.EventsAsync(s.Id, 2000, cts.Token);
            var obsTask = VS.LastObservationAsync(s.Id, cts.Token);
            var evs = await evTask;
            var obs = await obsTask;
            // 缩略图在后台解码（DecodePixelWidth 限制内存），冻结后交给 UI 线程
            var img = await Task.Run(() => LoadThumb(VS.CapturePath(obs)), cts.Token);
            if (cts.IsCancellationRequested || _detail?.Id != s.Id) return;
            _events = evs; _obs = obs;
            Timeline.ItemsSource = evs;
            Thumb.Source = img;
            ThumbHint.Text = img != null ? "" : obs == null ? "还没有观察记录" : obs.Pruned ? "截图已按保留策略清理" :
                             obs.Freshness == "unavailable" ? "窗口最小化或不可截图：画面不可用（控件树仍可读）" : "没有截图（只读取了控件树）";
            if (obs != null)
                ThumbMeta.Text = $"{VS.Fmt(obs.Ts)} · 来源 {obs.Source} · 可信度 {obs.Confidence:0.00} · {FreshText(obs.Freshness)} · 窗口 revision {obs.WindowRevision}" +
                                 (obs.ElementPath.Length > 0 ? $"\n元素路径：{obs.ElementPath}" : "") + (obs.NodeCount > 0 ? $" · 控件 {obs.NodeCount} 个" : "");
            var lastVerify = evs.FirstOrDefault(e => e.Detail.Contains("\"verified\"", StringComparison.Ordinal));
            if (lastVerify != null) Field("最近验证", VerifyText(lastVerify));
            var recov = evs.Where(e => e.To == "recovering" || e.Event.Contains("recover", StringComparison.OrdinalIgnoreCase)).Take(3).ToList();
            if (recov.Count > 0) Field("恢复记录", string.Join("\n", recov.Select(e => $"{VS.Fmt(e.Ts)} {e.Reason}（{VS.SourceText(e.Source)}）")));
        }
        catch (OperationCanceledException) { }
        catch (Exception ex)
        {
            if (_detail?.Id == s.Id) { Timeline.ItemsSource = new[] { new { Line = "读取失败：" + ex.Message } }; ThumbHint.Text = ""; }
        }
    }

    static string FreshText(string f) => f switch { "trusted" => "画面可信", "stale" => "画面可能过期", "unavailable" => "画面不可用", _ => f };

    static string VerifyText(VS.VisualEvent e)
    {
        try
        {
            using var doc = JsonDocument.Parse(e.Detail);
            var o = doc.RootElement;
            bool v = o.TryGetProperty("verified", out var vv) && vv.ValueKind == JsonValueKind.True;
            string exp = o.TryGetProperty("expected", out var ex) ? ex.ToString() : "";
            return $"{VS.Fmt(e.Ts)} {(v ? "✔ 已验证" : "✖ 未通过")}{(exp.Length > 0 ? " · 期望 " + exp : "")} · {e.Reason}";
        }
        catch (JsonException) { return e.Line; }
    }

    static BitmapSource? LoadThumb(string? path)
    {
        if (path == null) return null;
        try
        {
            var bi = new BitmapImage();
            using var fs = File.OpenRead(path);
            bi.BeginInit();
            bi.CacheOption = BitmapCacheOption.OnLoad;
            bi.DecodePixelWidth = 640;
            bi.StreamSource = fs;
            bi.EndInit();
            bi.Freeze();
            return bi;
        }
        catch (Exception) { return null; }
    }

    // ====================== 用户操作 ======================
    void UpdateButtons()
    {
        var s = _detail;
        bool open = s != null && !s.IsTerminal;
        BtnPause.IsEnabled = open && s!.State != "paused";
        BtnResume.IsEnabled = open && (s!.State is "paused" or "waiting_user" or "suspected_disconnected") && _snap?.Stopped != true;
        BtnCancel.IsEnabled = open;
        BtnCopy.IsEnabled = s != null;
        ActionResult.Text = "";
    }

    void Pause_Click(object sender, RoutedEventArgs e) => _ = DoControl("pause");
    void Resume_Click(object sender, RoutedEventArgs e) => _ = DoControl("resume");
    void Cancel_Click(object sender, RoutedEventArgs e)
    {
        var s = _detail;
        if (s == null) return;
        if (!ZeroDialog.Show(Window.GetWindow(this) ?? Application.Current.MainWindow, new DialogSpec("取消这个视觉任务？",
                $"{s.Label}「{s.Goal}」将被标记为「已取消」，执行它的 AI 下一步会收到取消通知。其他 AI 的视觉任务不受影响。此操作不能撤销。",
                DialogKind.Warning, "取消任务"))) return;
        _ = DoControl("cancel");
    }

    async Task DoControl(string action)
    {
        var s = _detail;
        if (s == null) return;
        try
        {
            await VS.ControlAsync(s.Id, action, s.Revision);
            AppLog.Write("视觉", $"用户{ActionText(action)}视觉会话 {s.Label}");
            _selectId = s.Id;
            _detail = null;                       // 强制重新读取详情
            await RefreshAsync();
            ActionResult.Text = $"已{ActionText(action)}";
            ActionResult.Foreground = (Brush)FindResource("Green");
        }
        catch (VS.ControlException ex)
        {
            ActionResult.Text = ex.Message;
            ActionResult.Foreground = (Brush)FindResource("Red");
            if (ex.Code == "REVISION_CONFLICT") { _detail = null; await RefreshAsync(); ActionResult.Text = ex.Message; }
        }
        catch (Exception ex)
        {
            AppLog.Error("视觉会话操作", ex);
            ActionResult.Text = $"{ActionText(action)}失败：{ex.Message}";
            ActionResult.Foreground = (Brush)FindResource("Red");
        }
    }

    static string ActionText(string a) => a switch { "pause" => "暂停", "resume" => "继续", "cancel" => "取消", _ => a };

    void Copy_Click(object sender, RoutedEventArgs e)
    {
        var s = _detail;
        if (s == null) return;
        try
        {
            Clipboard.SetText(VS.Diagnostics(s, _events, _obs));
            ActionResult.Text = "诊断信息已复制";
            ActionResult.Foreground = (Brush)FindResource("Green");
        }
        catch (Exception ex) { ActionResult.Text = "复制失败：" + ex.Message; }
    }

    // ====================== 测试导出 ======================
    public object DumpState()
    {
        var rows = (SessionList.ItemsSource as IEnumerable<Row>)?.ToList() ?? new List<Row>();
        int realized = 0;
        for (int i = 0; i < SessionList.Items.Count; i++) if (SessionList.ItemContainerGenerator.ContainerFromIndex(i) != null) realized++;
        int tlRealized = 0;
        for (int i = 0; i < Timeline.Items.Count; i++) if (Timeline.ItemContainerGenerator.ContainerFromIndex(i) != null) tlRealized++;
        return new
        {
            filter = _filter,
            rows = rows.Select(r => new { id = r.Id, label = r.S.Label, db_state = r.S.State, revision = r.S.Revision, state_text = r.StateText, glyph = r.Glyph,
                                          unknown = r.Unknown, title = r.Title, meta1 = r.Meta1, meta2 = r.Meta2, error = r.ErrorLine }),
            stats = new[] { StatRunning.Text, StatObserving.Text, StatWaiting.Text, StatRecovering.Text, StatLost.Text, StatDone.Text, StatRuntime.Text },
            banner = Banner.Visibility == Visibility.Visible ? BannerText.Text : "",
            service_up = ServiceUp,
            selected = (SessionList.SelectedItem as Row)?.Id,
            detail = new { state = DetailState.Text, title = DetailTitle.Text, meta = DetailMeta.Text, thumb = Thumb.Source != null, thumb_meta = ThumbMeta.Text,
                           timeline = Timeline.Items.Count, buttons = new { pause = BtnPause.IsEnabled, resume = BtnResume.IsEnabled, cancel = BtnCancel.IsEnabled } },
            list_items = SessionList.Items.Count, list_realized = realized, timeline_realized = tlRealized,
            refresh_count = RefreshCount, max_ui_block_ms = Math.Round(MaxUiBlockMs, 1),
        };
    }
}
