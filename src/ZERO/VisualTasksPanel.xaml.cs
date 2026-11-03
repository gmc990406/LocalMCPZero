using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Collections.Specialized;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Text.RegularExpressions;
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
/// 视觉工作台 ·「AI 视觉任务」：多个 AI 的视觉会话一览（矢量状态图标 + 文字）、详情（缩略图、元素路径、时间线、验证、恢复）、
/// 用户暂停 / 恢复 / 取消 / 复制诊断。所有数据库读取都在后台线程（带 CancellationToken），列表虚拟化。
/// 列表按会话 ID 增量更新（不整表替换，滚动位置和选中项保持不动）；详情同一会话只追加新事件，截图只在观察记录变化时重新读取。
/// 关闭窗口不会结束任何任务；MCP 服务心跳过期时显示「未知 / 等待重接」而不是猜测状态。
/// </summary>
public partial class VisualTasksPanel : UserControl
{
    /// <summary>列表行（可变 + 通知，增量刷新时原地更新，不重建容器）</summary>
    public sealed class Row : INotifyPropertyChanged
    {
        public VS.VisualSession S { get; private set; } = null!;
        public string Id => S.Id;
        public string IconKey { get; private set; } = "";
        public Geometry? Icon { get; private set; }
        public Brush IconBrush { get; private set; } = Brushes.Gray;
        public Brush StateBg { get; private set; } = Brushes.Transparent;
        public Brush TextBrush { get; private set; } = Brushes.Black;
        public string StateText { get; private set; } = "";
        public string Title { get; private set; } = "";
        public string Meta1 { get; private set; } = "";
        public string Meta2 { get; private set; } = "";
        public string ErrorLine { get; private set; } = "";
        public Visibility ErrorVisibility => ErrorLine.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        public bool Unknown { get; private set; }

        public event PropertyChangedEventHandler? PropertyChanged;

        public Row(VS.VisualSession s, string iconKey, Brush iconBrush, Brush stateBg, Brush textBrush, string stateText, string title,
                   string meta1, string meta2, string error, bool unknown)
        {
            S = s; IconKey = iconKey; Icon = IconOf(iconKey); IconBrush = iconBrush; StateBg = stateBg; TextBrush = textBrush; StateText = stateText;
            Title = title; Meta1 = meta1; Meta2 = meta2; ErrorLine = error; Unknown = unknown;
        }

        /// <summary>用新读取的数据原地更新；有变化才通知界面</summary>
        public bool Update(Row o)
        {
            bool changed = IconKey != o.IconKey || StateText != o.StateText || Title != o.Title || Meta1 != o.Meta1 || Meta2 != o.Meta2 ||
                           ErrorLine != o.ErrorLine || Unknown != o.Unknown || !SameColor(IconBrush, o.IconBrush) || !SameColor(TextBrush, o.TextBrush);
            S = o.S;
            if (!changed) return false;
            IconKey = o.IconKey; Icon = o.Icon; IconBrush = o.IconBrush; StateBg = o.StateBg; TextBrush = o.TextBrush; StateText = o.StateText;
            Title = o.Title; Meta1 = o.Meta1; Meta2 = o.Meta2; ErrorLine = o.ErrorLine; Unknown = o.Unknown;
            PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(string.Empty));
            return true;
        }

        static bool SameColor(Brush a, Brush b) => ReferenceEquals(a, b) || (a is SolidColorBrush x && b is SolidColorBrush y && x.Color == y.Color);
    }

    /// <summary>时间线一行：时间 | 图标 + 中文事件 | 原因 | 触发方；原始代码放在 Tip（悬停提示）</summary>
    public sealed record TimelineRow(long Seq, string Time, Geometry? Icon, Brush IconBrush, string EventText, string Reason, string Trigger, string Tip);

    /// <summary>仅用于测量对比：true 时退回旧的「每次刷新整表替换 ItemsSource」行为（--vision-list-mode=replace）</summary>
    public static bool LegacyReplaceList { get; set; }

    readonly DispatcherTimer _timer = new() { Interval = TimeSpan.FromSeconds(2) };
    CancellationTokenSource? _loadCts, _detailCts;
    Func<string> _mode = () => "restricted";
    string _filter = "open", _syncedFilter = "";
    string? _selectId, _pendingSelect, _fetchingId;
    VS.Snapshot? _snap;
    bool _truncated;
    readonly HashSet<string> _extra = new();                   // 通知点击定位到、但不在列表范围内的会话（单独按 ID 读取，置顶显示）
    readonly ObservableCollection<Row> _rows = new();
    readonly ObservableCollection<TimelineRow> _tl = new();
    VS.VisualSession? _detail;
    Row? _detailRow;
    List<VS.VisualEvent> _events = new();
    VS.VisualObservation? _obs;
    string? _obsId;
    long _maxSeq;
    int _detailGen;
    bool _detailBusy, _detailLoaded, _forceDetail;
    bool _loading;
    DateTime _lastRefresh = DateTime.MinValue;
    readonly Stopwatch _sw = new();

    /// <summary>「全部」视图条数多，自动刷新放慢到 6 秒一次（其它视图 2 秒）</summary>
    const double AllViewRefreshSeconds = 6;

    /// <summary>最近一次刷新（供视觉工作台「系统健康」页和测试导出使用）</summary>
    public VS.Snapshot? LastSnapshot => _snap;
    public event Action<VS.Snapshot>? Refreshed;
    public double MaxUiBlockMs { get; private set; }
    public int RefreshCount { get; private set; }
    /// <summary>列表集合整表重置次数（增量模式下只有切换过滤条件才会重置）</summary>
    public int ListResets { get; private set; }

    public VisualTasksPanel()
    {
        InitializeComponent();
        SessionList.ItemsSource = _rows;
        Timeline.ItemsSource = _tl;
        ((INotifyCollectionChanged)SessionList.Items).CollectionChanged += (_, e) => { if (e.Action == NotifyCollectionChangedAction.Reset) ListResets++; };
        _timer.Tick += (_, _) =>
        {
            if (!IsVisible) return;
            if (_filter == "all" && (DateTime.UtcNow - _lastRefresh).TotalSeconds < AllViewRefreshSeconds - 0.5) return;
            _ = RefreshAsync();
        };
        Loaded += (_, _) => { _timer.Start(); _ = RefreshAsync(); };
        Unloaded += (_, _) => { _timer.Stop(); _loadCts?.Cancel(); _detailCts?.Cancel(); };
        IsVisibleChanged += (_, _) => { if (IsVisible && IsLoaded) _ = RefreshAsync(); };
        UpdateButtons();
    }

    public void SetModeProvider(Func<string> mode) => _mode = mode;

    /// <summary>按窗口宽度档位调整：列表宽直接用 listCol（260 / 300 / 340），正文字号 12.5 / 13 / 13.5</summary>
    public void ApplySizeTier(double listCol, double gap, double shotMin)
    {
        ListCol.Width = new GridLength(listCol);
        ListGap.Width = new GridLength(gap);
        _thumbWidth = shotMin < 320 ? 200 : shotMin < 400 ? 240 : 300;
        _sTier = listCol < 280;
        Resources["VtMeta2Wrap"] = _sTier ? TextWrapping.NoWrap : TextWrapping.Wrap;     // size-s：列表第二行单行省略（悬停看全文）
        Resources["VtMeta2Max"] = _sTier ? 22.0 : 66.0;
        UpdateDetailLayout();
        double body = listCol < 280 ? 12.5 : listCol < 320 ? 13 : 13.5;
        Resources["VtBody"] = body;
        Resources["VtSmall"] = body - 1;
        Resources["VtTitle"] = body + 0.5;
        Resources["VtHead"] = body + 2.5;
    }

    double _thumbWidth = 240;
    bool _sTier, _compactDetail;
    /// <summary>详情卡片高度低于这个值时收起截图列（窗口高 800 时时间线不被挤出卡片）</summary>
    public const double CompactDetailHeight = 420;
    /// <summary>详情卡片低于这个值（窗口最小高 720）：两块最小高度压到 40 / 66，元信息单行省略，保证时间线行真正露出来</summary>
    public const double TinyDetailHeight = 400;
    /// <summary>回滞：已在紧凑档时，卡片高于这个值才退出（1280x800 卡片约 431，离 400 太近，避免横幅出现/消失时来回跳）</summary>
    public const double TinyLeaveHeight = 440;   // 实测：有状态横幅时 1120x800 卡片约 352，按 330 判定时间线会被卡片底裁掉约 21
    bool _tinyDetail;
    TextBlock? _agoField, _shotHint;

    void DetailCard_SizeChanged(object s, SizeChangedEventArgs e) { if (e.HeightChanged) UpdateDetailLayout(); }

    /// <summary>size-s 档或详情卡片高度 &lt; 420：截图列宽度为 0，字段占满整行，截图放到字段下方（同在可滚动区内）</summary>
    void UpdateDetailLayout()
    {
        bool compact = _sTier || (DetailCard.ActualHeight > 0 && DetailCard.ActualHeight < CompactDetailHeight);
        _compactDetail = compact;
        ThumbCol.Width = new GridLength(compact ? 0 : _thumbWidth);
        Grid.SetRow(ThumbPanel, compact ? 1 : 0);
        Grid.SetColumn(ThumbPanel, compact ? 0 : 1);
        ThumbPanel.Margin = compact ? new Thickness(0, 10, 0, 0) : new Thickness(0);
        ThumbPanel.MaxWidth = compact ? 360 : double.PositiveInfinity;
        ThumbPanel.HorizontalAlignment = compact ? HorizontalAlignment.Left : HorizontalAlignment.Stretch;
        Fields.Margin = compact ? new Thickness(0) : new Thickness(0, 0, 14, 0);
        if (_shotHint != null) _shotHint.Visibility = compact ? Visibility.Visible : Visibility.Collapsed;
        double ch = DetailCard.ActualHeight;
        bool tiny = ch > 0 && ch < (_tinyDetail ? TinyLeaveHeight : TinyDetailHeight);
        _tinyDetail = tiny;
        RowBody.MinHeight = tiny ? 40 : 90;
        RowTimeline.MinHeight = tiny ? 66 : 112;
        // 紧凑档字段区与时间线 1:1 分剩余高度（字段区自带滚动，时间线优先露出行）；常规 3:2
        var wantBody = new GridLength(tiny ? 1 : 3, GridUnitType.Star);
        if (RowBody.Height != wantBody) RowBody.Height = wantBody;
        var wantTl = new GridLength(tiny ? 1 : 2, GridUnitType.Star);
        if (RowTimeline.Height != wantTl) RowTimeline.Height = wantTl;
        DetailMeta.TextWrapping = tiny ? TextWrapping.NoWrap : TextWrapping.Wrap;          // 悬停看全文
        DetailMeta.TextTrimming = tiny ? TextTrimming.CharacterEllipsis : TextTrimming.None;
        TimelineTitle.Margin = tiny ? new Thickness(0, 6, 0, 4) : new Thickness(0, 10, 0, 6);
        var tlTag = _sTier || tiny ? "oneline" : null;                                    // 触发方列单行省略
        if (!Equals(Timeline.Tag, tlTag)) Timeline.Tag = tlTag;
    }

    /// <summary>时间线列表真正露在详情卡片内容区（以及面板）里的高度：max(0, min(内容区底, 面板底, 列表底) − 列表顶)。
    /// Timeline.ActualHeight 是布局高度，被卡片裁掉的部分也算在内，不能用来判断「看得见」</summary>
    public double TimelineVisibleHeight()
    {
        if (!Timeline.IsVisible || Timeline.ActualHeight <= 0 || DetailCard.ActualHeight <= 0) return 0;
        double top = Timeline.TranslatePoint(new Point(0, 0), this).Y;
        double contentBottom = DetailCard.TranslatePoint(new Point(0, DetailCard.ActualHeight - DetailCard.Padding.Bottom - DetailCard.BorderThickness.Bottom), this).Y;
        double bottom = Math.Min(Math.Min(contentBottom, ActualHeight), top + Timeline.ActualHeight);
        return Math.Max(0, bottom - top);
    }

    internal static Geometry? IconOf(string key) => Application.Current?.TryFindResource(key) as Geometry ?? Application.Current?.TryFindResource("Icon.Info") as Geometry;

    /// <summary>托盘通知点击 / 测试：定位到指定会话（切到「全部」过滤；不在列表范围内时按 ID 单独读取并置顶）</summary>
    public void SelectSession(string sid)
    {
        _pendingSelect = sid;
        if (_snap != null) ApplyList();
        _ = RefreshAsync();
    }

    public void SetFilter(string f)
    {
        _filter = f;
        foreach (RadioButton rb in FilterBar.Children) rb.IsChecked = (string)rb.Tag == f;
    }

    void Filter_Click(object s, RoutedEventArgs e)
    {
        _filter = (string)((RadioButton)s).Tag;
        ApplyList();
        if (_filter == "all") _ = RefreshAsync();
    }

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
            var snap = await VS.LoadAsync(_mode(), 0, cts.Token);       // 0 = 条数上限取策略 visual.ui.list_limit（默认 500）
            var extras = new List<VS.VisualSession>();
            foreach (var id in _extra.ToList())
            {
                if (snap.Sessions.Any(x => x.Id == id)) continue;
                var x = await VS.GetAsync(id, cts.Token);
                if (x != null) extras.Add(x); else _extra.Remove(id);
            }
            if (cts.IsCancellationRequested) return;
            _sw.Restart();
            _truncated = snap.Truncated;
            _snap = extras.Count > 0 ? snap with { Sessions = extras.Concat(snap.Sessions).ToList() } : snap;
            _lastRefresh = DateTime.UtcNow;
            ApplySnapshot();
            RefreshCount++;
            MaxUiBlockMs = Math.Max(MaxUiBlockMs, _sw.Elapsed.TotalMilliseconds);
            Refreshed?.Invoke(_snap);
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
        StatRunning.Text = $"运行 {st.Running}";
        StatObserving.Text = $"观察 {st.Observing}";
        StatWaiting.Text = $"等待 {st.Waiting}";
        StatRecovering.Text = $"恢复 {st.Recovering}";
        StatLost.Text = $"疑似失联 {st.Disconnected}";
        StatDone.Text = $"完成 {st.Completed}";
        StatRuntime.Text = s.Health is { Fresh: true } h
            ? $"Helper {h.Helpers} · 浏览器实例 {h.Browsers} · MCP 正常（{h.AgeSeconds:0} 秒前心跳）"
            : s.Health is { } old ? $"Helper — · 浏览器实例 — · MCP 未知 / 等待重接（最后心跳 {VS.Fmt(old.Ts)}）"
            : "Helper — · 浏览器实例 — · MCP 未知 / 等待重接（没有心跳）";
        // 文字一律深色，颜色只放在图标上；MCP 没有心跳时统计是「上次已知」的数，图标一律灰色
        bool up = ServiceUp;
        StatsStale.Visibility = up ? Visibility.Collapsed : Visibility.Visible;
        Brush Ic(string key) => (Brush)FindResource(up ? key : "TextTertiary");
        StatRunningIcon.Stroke = Ic("Accent");
        StatObservingIcon.Stroke = Ic("Accent");
        StatWaitingIcon.Stroke = Ic("Orange");
        StatRecoveringIcon.Stroke = Ic("Orange");
        StatDoneIcon.Stroke = Ic("Green");
        StatLostIcon.Stroke = (Brush)FindResource(up && st.Disconnected > 0 ? "Orange" : "TextTertiary");
        StatRuntimeIcon.Data = IconOf(ServiceUp ? "Icon.Info" : "Icon.Warning");
        StatRuntimeIcon.Stroke = (Brush)FindResource(ServiceUp ? "Accent" : "Orange");

        if (s.Error != null) ShowBanner(s.Error, warn: true);
        else if (s.Stopped) ShowBanner("紧急停止生效中：所有进行中的视觉任务已暂停，AI 不能继续操作。解除紧急停止后，需要在这里逐个「恢复」。", warn: true, icon: "Icon.Stop", color: "Red", bg: "DangerTintBg");
        else if (!s.Enabled) ShowBanner("视觉会话功能已关闭（visual_sessions.enabled = 0）：AI 走旧的界面操作流程，这里只显示历史记录。", warn: false);
        else if (!ServiceUp) ShowBanner("未知 / 等待重接：ZERO 的 MCP 服务当前没有心跳（可能已停止或正在重启）。下面是最后一次记录的状态，不代表任务已完成；服务恢复后会自动刷新。", warn: true);
        else Banner.Visibility = Visibility.Collapsed;
        ApplyList();
    }

    void ShowBanner(string text, bool warn, string? icon = null, string? color = null, string? bg = null)
    {
        BannerText.Text = text;
        Banner.Background = (Brush)FindResource(bg ?? (warn ? "WarnTintBg" : "InfoTintBg"));
        BannerIcon.Data = IconOf(icon ?? (warn ? "Icon.Warning" : "Icon.Info"));
        BannerIcon.Stroke = (Brush)FindResource(color ?? (warn ? "Orange" : "Accent"));
        Banner.Visibility = Visibility.Visible;
    }

    /// <summary>按会话 ID 增量同步列表：原地更新、插入、删除、移动；不整表替换（切换过滤条件时才重置）</summary>
    void SyncRows(List<Row> desired)
    {
        if (_syncedFilter != _filter)
        {
            _syncedFilter = _filter;
            _rows.Clear();
            foreach (var d in desired) _rows.Add(d);
            return;
        }
        var want = new HashSet<string>(desired.Select(d => d.Id));
        for (int i = _rows.Count - 1; i >= 0; i--) if (!want.Contains(_rows[i].Id)) _rows.RemoveAt(i);
        var have = _rows.ToDictionary(r => r.Id);
        for (int i = 0; i < desired.Count; i++)
        {
            var d = desired[i];
            if (i < _rows.Count && _rows[i].Id == d.Id) { _rows[i].Update(d); continue; }
            if (have.TryGetValue(d.Id, out var ex))
            {
                int j = _rows.IndexOf(ex);
                if (j != i) _rows.Move(j, i);
                ex.Update(d);
            }
            else _rows.Insert(i, d);
        }
    }

    void ApplyList()
    {
        if (_snap == null) return;
        var desired = _snap.Sessions.Where(Visible).Select(MakeRow).ToList();
        var keep = _pendingSelect ?? _selectId ?? (SessionList.SelectedItem as Row)?.Id;
        IList<Row> rows;
        if (LegacyReplaceList) { SessionList.ItemsSource = desired; rows = desired; }
        else
        {
            if (!ReferenceEquals(SessionList.ItemsSource, _rows)) SessionList.ItemsSource = _rows;
            SyncRows(desired);
            rows = _rows;
        }
        var sel = rows.FirstOrDefault(r => r.Id == keep);
        if (sel == null && _pendingSelect != null)
        {
            // 要定位的会话不在当前过滤条件里：切到「全部」再找；列表范围里也没有（超过条数上限或超过 24 小时）就按 ID 单独读取并置顶
            if (_filter != "all" && _snap.Sessions.Any(x => x.Id == _pendingSelect)) { SetFilter("all"); ApplyList(); return; }
            if (!_snap.Sessions.Any(x => x.Id == _pendingSelect)) _ = FetchPinnedAsync(_pendingSelect);
        }
        if (sel == null) sel = rows.FirstOrDefault();
        if (!ReferenceEquals(SessionList.SelectedItem, sel)) SessionList.SelectedItem = sel;
        if (sel != null && sel.Id == _pendingSelect) { SessionList.ScrollIntoView(sel); _pendingSelect = null; }
        UpdateCountText(rows.Count);
        EmptyHint.Text = _snap.Sessions.Count == 0 ? "还没有 AI 视觉任务。\nAI 调用 visual_start 后会出现在这里。" : "当前过滤条件下没有任务";
        EmptyHint.Visibility = rows.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        if (sel == null) ShowDetail(null);
        else if (_detail == null || _detail.Id != sel.Id) ShowDetail(sel);
        else UpdateDetail(sel);
    }

    void UpdateCountText(int shown)
    {
        var s = _snap!;
        int open = s.Sessions.Count(x => !x.IsTerminal);
        string every = _filter == "all" ? $"每 {AllViewRefreshSeconds:0} 秒自动刷新" : "每 2 秒自动刷新";
        CountText.Text = _truncated
            ? $"仅显示最近 {s.Limit} 条，共 {s.Stats.Total} 条（24 小时内）· 当前视图 {shown} 条 · {every}"
            : $"显示 {shown} 条 · 未结束 {open} 条 · 共 {s.Stats.Total} 条（24 小时内）· {every}";
    }

    async Task FetchPinnedAsync(string id)
    {
        if (_fetchingId == id) return;
        _fetchingId = id;
        try
        {
            var x = await VS.GetAsync(id, CancellationToken.None);
            if (_pendingSelect != id || _snap == null) return;
            if (x == null)
            {
                _pendingSelect = null;
                ActionResult.Text = "要定位的视觉任务已不存在（可能已按保留策略清理）";
                ActionResult.Foreground = (Brush)FindResource("TextSecondary");
                return;
            }
            _extra.Add(id);
            _snap = _snap with { Sessions = new[] { x }.Concat(_snap.Sessions.Where(s => s.Id != id)).ToList() };
            if (_filter != "all") SetFilter("all");
            ApplyList();
        }
        catch (Exception ex) { AppLog.Error("视觉任务定位", ex); }
        finally { _fetchingId = null; }
    }

    static double Now => DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;

    static string Ago(double ts)
    {
        if (ts <= 0) return "—";
        var sec = Math.Max(0, Now - ts);
        return sec < 60 ? $"{sec:0} 秒前" : sec < 3600 ? $"{sec / 60:0} 分钟前" : sec < 86400 ? $"{sec / 3600:0.#} 小时前" : VS.Fmt(ts);
    }

    /// <summary>状态图标颜色（只用于图标和浅色底，文字一律深色）</summary>
    static string StateColorKey(string state) => state switch
    {
        "completed" => "Green", "cancelled" => "TextTertiary", "failed" => "Red", "abandoned" => "Orange",
        "suspected_disconnected" or "waiting_user" or "paused" or "recovering" => "Orange",
        "" => "TextTertiary",
        _ => "Accent",
    };

    /// <summary>界面上显示的状态：服务心跳过期时，未结束的会话一律显示「未知 / 等待重接」（附上次已知状态），绝不显示成完成</summary>
    public (string IconKey, string Text, string Color, bool Unknown) Display(VS.VisualSession s)
    {
        if (s.IsTerminal) return (VS.StateIconKey(s.State), VS.StateText(s.State), StateColorKey(s.State), false);
        if (!ServiceUp) return ("Icon.Info", "未知 / 等待重接", "Orange", true);
        return s.State switch
        {
            "suspected_disconnected" => (VS.StateIconKey(s.State), "疑似失联", "Orange", true),
            _ => (VS.StateIconKey(s.State), VS.StateText(s.State), StateColorKey(s.State), false),
        };
    }

    static Brush Tint(Brush b) => b is SolidColorBrush sc ? Freeze(new SolidColorBrush(Color.FromArgb(0x1F, sc.Color.R, sc.Color.G, sc.Color.B))) : Brushes.Transparent;
    static Brush Freeze(SolidColorBrush b) { b.Freeze(); return b; }

    Row MakeRow(VS.VisualSession s)
    {
        var d = Display(s);
        var fg = (Brush)FindResource(d.Color);
        var fresh = VS.Freshness(s, _snap!.ActiveSeconds, _snap.IdleSeconds);
        string last = s.IsTerminal ? $"结束 {VS.Fmt(s.FinishedAt)}"
                    : d.Unknown ? $"最后活动 {VS.Fmt(s.LastContact)}（{Ago(s.LastContact)}）· 当前状态未知" + (ServiceUp ? "" : $" · 上次已知：{VS.StateText(s.State)}")
                    : $"最后活动 {Ago(s.LastContact)} · {fresh.Text}";
        string queue = s.QueueSeconds >= 0.5 ? $" · 排队 {s.QueueSeconds:0.#} 秒" : "";
        return new Row(s, d.IconKey, fg, Tint(fg), (Brush)FindResource(s.IsTerminal ? "TextSecondary" : "TextPrimary"), d.Text,
            $"{s.Label} · {(s.Goal.Length > 0 ? s.Goal : "（未填写任务）")}",
            $"{s.Who} · {(s.Target.Length > 0 ? s.Target : "目标未确定")}" + (s.Phase.Length > 0 ? $" · 阶段：{s.Phase}" : ""),
            $"{last} · 操作 {s.OpCount} 次{queue} · 开始 {VS.Fmt(s.StartedAt > 0 ? s.StartedAt : s.CreatedAt)}",
            s.LastErrorCode.Length > 0 && !(s.State == "completed") ? s.LastErrorCode + (s.LastError.Length > 0 ? "：" + s.LastError : "") : "",
            d.Unknown);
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
            DetailStateIcon.Data = IconOf("Icon.Info"); DetailStateIcon.Stroke = (Brush)FindResource("TextTertiary");
            DetailStateBox.Background = (Brush)FindResource("ChipBg");
            return;
        }
        var s = r.S;
        DetailState.Text = r.StateText;
        DetailStateIcon.Data = r.Icon; DetailStateIcon.Stroke = r.IconBrush; DetailStateBox.Background = r.StateBg;
        DetailTitle.Text = $"{s.Label} · {(s.Goal.Length > 0 ? s.Goal : "（未填写任务）")}";
        DetailMeta.Text = $"{s.Who} · {(s.Target.Length > 0 ? s.Target : "目标未确定")} · 类型 {s.Kind} · revision {s.Revision}" +
                          (r.Unknown ? $" · 最后活动 {VS.Fmt(s.LastContact)}（{Ago(s.LastContact)}），当前状态未知" : "");
    }

    /// <summary>切换到另一个会话：清空并完整读取（读取超过 400 毫秒才显示「正在读取」，避免闪烁）</summary>
    void ShowDetail(Row? r)
    {
        _detailCts?.Cancel();
        int gen = ++_detailGen;
        _detail = r?.S; _detailRow = r;
        _events = new(); _obs = null; _obsId = null; _maxSeq = 0; _detailLoaded = false; _detailBusy = false; _forceDetail = false;
        _tl.Clear();
        Thumb.Source = null; ThumbHint.Text = ""; ThumbMeta.Text = "";
        UpdateHeader(r);
        UpdateButtons();
        ActionResult.Text = "";
        RebuildFields();
        TimelineTitle.Text = "时间线";
        if (r == null) return;
        _ = ShowLoadingHintLater(gen);
        _ = LoadDetailAsync(r.S, full: true, gen);
    }

    /// <summary>同一会话的定时刷新：头部 / 字段原地更新，时间线只追加新事件</summary>
    void UpdateDetail(Row r)
    {
        bool revChanged = _detail!.Revision != r.S.Revision || _forceDetail;
        _detail = r.S; _detailRow = r; _forceDetail = false;
        UpdateHeader(r);
        if (revChanged) UpdateButtons();
        RebuildFields();
        if (!_detailBusy && _detailLoaded) _ = LoadDetailAsync(r.S, full: false, _detailGen);
    }

    async Task ShowLoadingHintLater(int gen)
    {
        await Task.Delay(400);
        if (gen != _detailGen || _detailLoaded) return;
        TimelineTitle.Text = "时间线（正在读取…）";
        if (Thumb.Source == null) ThumbHint.Text = "正在读取最近一次观察…";
    }

    string _fieldsKey = "";
    public int FieldsRebuilds { get; private set; }

    /// <summary>字段区只在会话 revision、事件或最后活动时间（是否未知）变化时重建；「几秒前」文字不参与判断，
    /// 定时刷新只改「最后活动」那一个 TextBlock 的 Text</summary>
    void RebuildFields()
    {
        var r = _detailRow;
        var key = r == null ? "" : $"{r.Id}|{r.S.Revision}|{_events.Count}|{_maxSeq}|{r.S.LastContact}|{r.Unknown}";
        if (key == _fieldsKey && (r == null || Fields.Children.Count > 0))
        {
            if (r != null && _agoField != null) { var a = LastActivityText(r); if (_agoField.Text != a) _agoField.Text = a; }
            return;
        }
        _fieldsKey = key;
        FieldsRebuilds++;
        Fields.Children.Clear(); Fields.RowDefinitions.Clear();
        _agoField = null;
        if (r == null) return;
        var s = r.S;
        Field("任务", s.Goal.Length > 0 ? s.Goal : "—");
        Field("目标", s.Target.Length > 0 ? s.Target : "—");
        Field("当前阶段", s.Phase.Length > 0 ? s.Phase : "—");
        _agoField = Field("最后活动", LastActivityText(r));
        Field("开始 / 结束", $"{VS.Fmt(s.StartedAt > 0 ? s.StartedAt : s.CreatedAt)} → {(s.FinishedAt > 0 ? VS.Fmt(s.FinishedAt) : "未结束")}");
        if (s.WaitReason.Length > 0) Field("等待原因", WaitText(s.WaitReason));
        Field("排队等待", s.QueueSeconds > 0 ? $"{s.QueueSeconds:0.#} 秒" : "无");
        Field("操作次数", $"{s.OpCount} 次 · 重试 {s.RetryCount} 次");
        Field("最近动作 / 验证", s.LastAction.Length > 0 ? $"{s.LastAction} → {Code(s.LastResultCode)}" : "还没有执行动作");
        if (s.LastErrorCode.Length > 0) Field("错误", $"{s.LastErrorCode}{(s.LastError.Length > 0 ? "：" + s.LastError : "")}", "Icon.Error");
        if (s.RecoveryStrategy.Length > 0 || s.State == "recovering") Field("恢复", (s.RecoveryStrategy.Length > 0 ? s.RecoveryStrategy : "等待 AI 重新观察") + $" · 已重试 {s.RetryCount} 次（有副作用的动作不会自动重放）");
        if (s.Summary.Length > 0) Field("总结 / 证据", s.Summary);
        if (s.TaskId.Length > 0) Field("关联治理任务", s.TaskId);
        var lastVerify = _events.FirstOrDefault(e => e.Detail.Contains("\"verified\"", StringComparison.Ordinal));
        if (lastVerify != null) Field("最近验证", VerifyText(lastVerify, out var ok), ok ? "Icon.Check" : "Icon.Error");
        var recov = _events.Where(e => e.To == "recovering" || e.Event.Contains("recover", StringComparison.OrdinalIgnoreCase)).Take(3).ToList();
        if (recov.Count > 0) Field("恢复记录", string.Join("\n", recov.Select(e => $"{VS.Fmt(e.Ts)} {CleanReason(e.Reason)}（{VS.SourceText(e.Source)}）")));
        // 紧凑布局（截图移到字段下方）：第一行右侧提示「截图↓」，点击滚到截图
        if (_shotHint == null)
        {
            _shotHint = new TextBlock { Text = "截图↓", Margin = new Thickness(12, 3, 0, 3), VerticalAlignment = VerticalAlignment.Top,
                                        Cursor = System.Windows.Input.Cursors.Hand, ToolTip = "截图在字段下方，点击跳到截图" };
            _shotHint.SetResourceReference(TextBlock.FontSizeProperty, "VtSmall");
            _shotHint.SetResourceReference(TextBlock.ForegroundProperty, "TextSecondary");
            _shotHint.MouseLeftButtonUp += (_, _) => ThumbPanel.BringIntoView();
        }
        _shotHint.Visibility = _compactDetail ? Visibility.Visible : Visibility.Collapsed;
        Grid.SetRow(_shotHint, 0); Grid.SetColumn(_shotHint, 2);
        Fields.Children.Add(_shotHint);
    }

    static string LastActivityText(Row r) => $"{VS.Fmt(r.S.LastContact)}（{Ago(r.S.LastContact)}）" + (r.Unknown ? " · 当前状态未知" : "");

    static string Code(string c) => c switch { "" => "—", "OK" => "OK（已验证）", _ => c };
    static string WaitText(string w) => w switch
    {
        "user_pause" => "用户在 ZERO 中暂停", "EMERGENCY_STOP" => "紧急停止", _ when w.StartsWith("ai_pause") => "AI 主动暂停：" + w[8..].TrimStart(':', ' '),
        _ => w,
    };

    /// <summary>字段一行；iconKey 不为空时值前加一个小图标（错误 / 验证结果），文字保持深色</summary>
    TextBlock Field(string label, string value, string? iconKey = null)
    {
        int row = Fields.RowDefinitions.Count;
        Fields.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        var l = new TextBlock { Text = label, Style = (Style)FindResource("FieldLabel") };
        var v = new TextBlock { Text = value, Style = (Style)FindResource("FieldValue") };
        UIElement cell = v;
        if (iconKey != null)
        {
            var path = new System.Windows.Shapes.Path { Style = (Style)FindResource("StateIcon24"), Data = IconOf(iconKey),
                                                        Stroke = (Brush)FindResource(iconKey == "Icon.Check" ? "Green" : "Red") };
            var box = new Viewbox { Width = 13, Height = 13, Margin = new Thickness(0, 5, 5, 0), VerticalAlignment = VerticalAlignment.Top, Child = path };
            var dock = new DockPanel();
            DockPanel.SetDock(box, Dock.Left);
            dock.Children.Add(box); dock.Children.Add(v);
            cell = dock;
        }
        Grid.SetRow(l, row); Grid.SetRow(cell, row); Grid.SetColumn(cell, 1);
        Fields.Children.Add(l); Fields.Children.Add(cell);
        return v;
    }

    async Task LoadDetailAsync(VS.VisualSession s, bool full, int gen)
    {
        _detailBusy = true;
        var cts = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        if (full) _detailCts = cts;
        try
        {
            var evTask = VS.EventsAsync(s.Id, full ? 2000 : 500, cts.Token, full ? 0 : _maxSeq);
            var obsTask = VS.LastObservationAsync(s.Id, cts.Token);
            var evs = await evTask;
            var obs = await obsTask;
            if (cts.IsCancellationRequested || gen != _detailGen) return;
            bool newObs = full || (obs?.Id ?? "") != (_obsId ?? "");
            // 缩略图只在观察记录变化时重新读取；后台解码（DecodePixelWidth 限制内存），冻结后交给 UI 线程
            BitmapSource? img = newObs ? await Task.Run(() => LoadThumb(VS.CapturePath(obs)), cts.Token) : null;
            if (cts.IsCancellationRequested || gen != _detailGen) return;
            if (evs.Count > 0)
            {
                _maxSeq = Math.Max(_maxSeq, evs.Max(e => e.Seq));
                for (int i = evs.Count - 1; i >= 0; i--) _tl.Insert(0, MakeTimelineRow(evs[i]));
                while (_tl.Count > 2000) _tl.RemoveAt(_tl.Count - 1);
                _events = evs.Concat(_events).Take(2000).ToList();
            }
            if (newObs)
            {
                _obs = obs; _obsId = obs?.Id ?? "";
                Thumb.Source = img;
                ThumbHint.Text = img != null ? "" : obs == null ? "还没有观察记录" : obs.Pruned ? "截图已按保留策略清理" :
                                 obs.Freshness == "unavailable" ? "窗口最小化或不可截图：画面不可用（控件树仍可读）" : "没有截图（只读取了控件树）";
                ThumbMeta.Text = obs == null ? "" :
                    $"{VS.Fmt(obs.Ts)} · 来源 {obs.Source} · 可信度 {obs.Confidence:0.00} · {FreshText(obs.Freshness)} · 窗口 revision {obs.WindowRevision}" +
                    (obs.NodeCount > 0 ? $" · 控件 {obs.NodeCount} 个" : "") + (obs.ElementPath.Length > 0 ? $"\n元素路径：{obs.ElementPath}" : "");
            }
            if (full || evs.Count > 0) RebuildFields();
            _detailLoaded = true;
            TimelineTitle.Text = $"时间线（{_tl.Count} 条，最新在上）";
        }
        catch (OperationCanceledException) { }
        catch (Exception ex)
        {
            if (gen == _detailGen) { TimelineTitle.Text = "时间线（读取失败：" + ex.Message + "）"; ThumbHint.Text = ""; _detailLoaded = true; }
        }
        finally { if (gen == _detailGen) _detailBusy = false; }
    }

    static readonly Regex CodePrefix = new(@"^[A-Z][A-Z0-9_]{2,}\s*[：:]\s*", RegexOptions.Compiled);
    static readonly Regex FinishRe = new(@"^visual_finish\((\w+)\)$", RegexOptions.Compiled);

    /// <summary>原因列只放中文说明：去掉开头的错误码（SERVICE_RESTART：…），原始文字在悬停提示里</summary>
    static string CleanReason(string r)
    {
        if (r.Length == 0) return "—";
        var m = FinishRe.Match(r);
        if (m.Success) return "AI 结束任务（" + VS.StateText(m.Groups[1].Value) + "）";
        if (r.StartsWith("visual_start", StringComparison.Ordinal)) return "AI 开始视觉任务" + r["visual_start".Length..];
        var c = CodePrefix.Replace(r, "");
        return c.Length > 0 ? c : r;
    }

    static string EventText(VS.VisualEvent e) => e.Event switch
    {
        "state" => e.From == e.To || e.From.Length == 0 ? VS.StateText(e.To) : $"{VS.StateText(e.From)} → {VS.StateText(e.To)}",
        "created" => "创建会话",
        "window_rebound" => "重新绑定窗口",
        "window_changed" => "目标窗口有变化",
        "step_result_after_interrupt" => "中断后补记步骤结果",
        _ => e.To.Length > 0 && e.From != e.To ? $"{VS.StateText(e.From)} → {VS.StateText(e.To)}" : "其他事件",
    };

    static string EventIcon(VS.VisualEvent e) => e.Event switch
    {
        "created" => "Icon.Plus", "window_rebound" => "Icon.Refresh", "window_changed" => "Icon.Warning", "step_result_after_interrupt" => "Icon.Info",
        _ => VS.StateIconKey(e.To),
    };

    TimelineRow MakeTimelineRow(VS.VisualEvent e)
    {
        var icon = EventIcon(e);
        var color = e.Event == "window_changed" ? "Orange" : e.Event == "created" ? "Accent" : StateColorKey(e.To);
        string who = VS.SourceText(e.Source) + (e.Actor.Length > 0 && e.Source != "system" ? " · " + e.Actor : "");
        string tip = e.Line + (e.TraceId.Length > 0 ? $" [trace {e.TraceId}]" : "") + $"\n事件 {e.Event} · 状态 {e.From} → {e.To} · revision {e.Revision}";
        return new TimelineRow(e.Seq, VS.Local(e.Ts).ToString("HH:mm:ss"), IconOf(icon), (Brush)FindResource(color), EventText(e), CleanReason(e.Reason), who, tip);
    }

    static string FreshText(string f) => f switch { "trusted" => "画面可信", "stale" => "画面可能过期", "unavailable" => "画面不可用", _ => f };

    static string VerifyText(VS.VisualEvent e, out bool ok)
    {
        ok = false;
        try
        {
            using var doc = JsonDocument.Parse(e.Detail);
            var o = doc.RootElement;
            ok = o.TryGetProperty("verified", out var vv) && vv.ValueKind == JsonValueKind.True;
            string exp = o.TryGetProperty("expected", out var ex) ? ex.ToString() : "";
            return $"{VS.Fmt(e.Ts)} {(ok ? "已验证" : "未通过")}{(exp.Length > 0 ? " · 期望 " + exp : "")} · {CleanReason(e.Reason)}";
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
            _forceDetail = true;                  // 同一会话：原地刷新详情（不清空、不闪烁）
            await RefreshAsync();
            ActionResult.Text = $"已{ActionText(action)}";
            ActionResult.Foreground = (Brush)FindResource("TextPrimary");
        }
        catch (VS.ControlException ex)
        {
            ActionResult.Text = ex.Message;
            ActionResult.Foreground = (Brush)FindResource("TextPrimary");
            if (ex.Code == "REVISION_CONFLICT") { _forceDetail = true; await RefreshAsync(); ActionResult.Text = ex.Message; }
        }
        catch (Exception ex)
        {
            AppLog.Error("视觉会话操作", ex);
            ActionResult.Text = $"{ActionText(action)}失败：{ex.Message}";
            ActionResult.Foreground = (Brush)FindResource("TextPrimary");
        }
    }

    static string ActionText(string a) => a switch { "pause" => "暂停", "resume" => "恢复", "cancel" => "取消", _ => a };

    void Copy_Click(object sender, RoutedEventArgs e)
    {
        var s = _detail;
        if (s == null) return;
        try
        {
            Clipboard.SetText(VS.Diagnostics(s, _events, _obs));
            ActionResult.Text = "诊断信息已复制（窗口标题和网址参数已隐藏）";
            ActionResult.Foreground = (Brush)FindResource("TextPrimary");
        }
        catch (Exception ex) { ActionResult.Text = "复制失败：" + ex.Message; }
    }

    // ====================== 测试导出 / 测量 ======================
    static ScrollViewer? FindScroll(DependencyObject d)
    {
        if (d is ScrollViewer sv) return sv;
        for (int i = 0; i < VisualTreeHelper.GetChildrenCount(d); i++) if (FindScroll(VisualTreeHelper.GetChild(d, i)) is { } f) return f;
        return null;
    }

    List<object> RealizedContainers()
    {
        var list = new List<object>();
        for (int i = 0; i < SessionList.Items.Count; i++) if (SessionList.ItemContainerGenerator.ContainerFromIndex(i) is { } c) list.Add(c);
        return list;
    }

    /// <summary>
    /// 测量「定时刷新会不会让列表跳回顶部 / 闪烁」：切到「全部」、滚到中间、选中一行，强制刷新 3 次，
    /// 比较刷新前后的滚动位置、选中项、可见行容器是否被重建、集合是否整表重置。
    /// </summary>
    public async Task<object> ScrollProbeAsync()
    {
        SetFilter("all"); ApplyList();
        await Task.Delay(300);
        SessionList.UpdateLayout();
        var sv = FindScroll(SessionList);
        if (sv == null || _rows.Count + SessionList.Items.Count == 0) return new { ok = false, reason = "no list" };
        sv.ScrollToVerticalOffset(sv.ScrollableHeight / 2);
        await Dispatcher.InvokeAsync(() => { }, DispatcherPriority.Background);
        await Task.Delay(300);
        SessionList.UpdateLayout();
        // 选中可见区域中间的一行
        var before = RealizedContainers();
        if (before.Count > 0 && ((FrameworkElement)before[before.Count / 2]).DataContext is Row mid) { SessionList.SelectedItem = mid; _selectId = mid.Id; }
        await Task.Delay(100);
        SessionList.UpdateLayout();
        double off0 = sv.VerticalOffset, ext0 = sv.ScrollableHeight;
        var sel0 = (SessionList.SelectedItem as Row)?.Id;
        before = RealizedContainers();
        var firstBefore = before.Count > 0 ? ((FrameworkElement)before[0]).DataContext as Row : null;
        int resets0 = ListResets, maxJump = 0;
        double minOff = off0, maxOff = off0;
        var sw = Stopwatch.StartNew();
        for (int k = 0; k < 3; k++)
        {
            _lastRefresh = DateTime.MinValue;
            await RefreshAsync();
            // 刷新后立刻（同一帧布局后）取一次滚动位置：整表替换时这里会看到跳到 0 再被恢复的中间态
            SessionList.UpdateLayout();
            minOff = Math.Min(minOff, sv.VerticalOffset); maxOff = Math.Max(maxOff, sv.VerticalOffset);
            await Task.Delay(250);
            SessionList.UpdateLayout();
            minOff = Math.Min(minOff, sv.VerticalOffset); maxOff = Math.Max(maxOff, sv.VerticalOffset);
            maxJump = (int)Math.Max(maxJump, Math.Abs(sv.VerticalOffset - off0));
        }
        var after = RealizedContainers();
        int reused = after.Count(c => before.Contains(c));
        var firstAfter = after.Count > 0 ? ((FrameworkElement)after[0]).DataContext as Row : null;
        return new
        {
            ok = true,
            mode = LegacyReplaceList ? "replace_itemssource" : "incremental",
            items = SessionList.Items.Count,
            scrollable = Math.Round(ext0, 1),
            offset_before = Math.Round(off0, 1),
            offset_after = Math.Round(sv.VerticalOffset, 1),
            offset_min_seen = Math.Round(minOff, 1),
            offset_max_seen = Math.Round(maxOff, 1),
            max_jump_px = maxJump,
            jumped_to_top = sv.VerticalOffset < 1 && off0 > 1,
            selected_before = sel0,
            selected_after = (SessionList.SelectedItem as Row)?.Id,
            selection_kept = sel0 == (SessionList.SelectedItem as Row)?.Id,
            first_visible_same_row = firstBefore != null && ReferenceEquals(firstBefore, firstAfter),
            first_visible_same_id = firstBefore?.Id == firstAfter?.Id,
            realized_before = before.Count,
            realized_after = after.Count,
            containers_reused = reused,
            collection_resets = ListResets - resets0,
            refreshes = 3,
            elapsed_ms = sw.ElapsedMilliseconds,
        };
    }

    public object DumpState()
    {
        var rows = (SessionList.ItemsSource as IEnumerable<Row>)?.ToList() ?? new List<Row>();
        int realized = RealizedContainers().Count;
        int tlRealized = 0;
        for (int i = 0; i < Timeline.Items.Count; i++) if (Timeline.ItemContainerGenerator.ContainerFromIndex(i) != null) tlRealized++;
        return new
        {
            filter = _filter,
            rows = rows.Select(r => new { id = r.Id, label = r.S.Label, db_state = r.S.State, revision = r.S.Revision, state_text = r.StateText, icon = r.IconKey,
                                          icon_ok = r.Icon != null, unknown = r.Unknown, title = r.Title, meta1 = r.Meta1, meta2 = r.Meta2, error = r.ErrorLine }),
            stats = new[] { StatRunning.Text, StatObserving.Text, StatWaiting.Text, StatRecovering.Text, StatLost.Text, StatDone.Text, StatRuntime.Text },
            count_text = CountText.Text,
            truncated = _truncated,
            banner = Banner.Visibility == Visibility.Visible ? BannerText.Text : "",
            service_up = ServiceUp,
            selected = (SessionList.SelectedItem as Row)?.Id,
            detail = new { state = DetailState.Text, title = DetailTitle.Text, meta = DetailMeta.Text, thumb = Thumb.Source != null, thumb_meta = ThumbMeta.Text,
                           timeline = Timeline.Items.Count, timeline_title = TimelineTitle.Text,
                           timeline_height = Math.Round(Timeline.ActualHeight, 1), card_height = Math.Round(DetailCard.ActualHeight, 1),
                           timeline_visible_height = Math.Round(TimelineVisibleHeight(), 1), tiny = _tinyDetail,
                           meta_single_line = DetailMeta.TextWrapping == TextWrapping.NoWrap,
                           trigger_single_line = Equals(Timeline.Tag, "oneline"),
                           timeline_first_row_h = Math.Round((Timeline.ItemContainerGenerator.ContainerFromIndex(0) as FrameworkElement)?.ActualHeight ?? 0, 1),
                           shot_hint = _shotHint != null && _shotHint.Parent == Fields && _shotHint.Visibility == Visibility.Visible,
                           compact = _compactDetail, thumb_col = ThumbCol.ActualWidth,
                           field_labels = Fields.Children.OfType<TextBlock>().Where(f => Grid.GetColumn(f) == 0).Select(f => f.Text).ToList(),
                           fields_rebuilds = FieldsRebuilds, stats_stale = StatsStale.Visibility == Visibility.Visible,
                           banner_bg = (Banner.Background as SolidColorBrush)?.Color.ToString() ?? "",
                           timeline_head = _tl.Take(5).Select(t => new { t.Time, t.EventText, t.Reason, t.Trigger, icon_ok = t.Icon != null }),
                           buttons = new { pause = BtnPause.IsEnabled, resume = BtnResume.IsEnabled, cancel = BtnCancel.IsEnabled } },
            list_items = SessionList.Items.Count, list_realized = realized, timeline_realized = tlRealized, list_resets = ListResets,
            refresh_count = RefreshCount, max_ui_block_ms = Math.Round(MaxUiBlockMs, 1),
        };
    }
}
