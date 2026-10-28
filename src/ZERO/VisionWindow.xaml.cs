using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;
using ZERO.Services;

namespace ZERO;

/// <summary>视觉工作台：AI 视觉任务一览（默认）、窗口观测（画面 / 控件树）、操作记录、权限范围、系统健康；批准 AI 的操作请求、紧急停止。
/// 所有截图、控件树、日志读取都在后台线程完成，不阻塞界面；关闭窗口不会结束任何任务。</summary>
public partial class VisionWindow : UserControl, ISizeTierAware
{
    static readonly HashSet<string> Protected = new(StringComparer.OrdinalIgnoreCase)
        { "consent.exe", "LogonUI.exe", "CredentialUIBroker.exe", "LockApp.exe", "SecureHealthSystray.exe" };

    /// <summary>系统安全窗口和 ZERO 主程序自己的窗口（含授权、审批界面）不能授权给 AI</summary>
    static bool IsProtected(string process, long pid) => Protected.Contains(process) || pid == Environment.ProcessId;

    readonly AppSettings _settings;
    readonly IServiceHost? _host;
    readonly DispatcherTimer _timer = new() { Interval = TimeSpan.FromSeconds(3) };
    List<WinInfo> _all = new();
    WinInfo? _win;
    string _view = "shot";
    string _section = "tasks";
    CancellationTokenSource? _shotCts;
    int _lastRequests = -1;
    string ScopeKey => "ui.observe_mode." + Mode;
    string ProcessesKey => "ui.allowed_processes." + Mode;
    bool ObserveAll => GovernanceStore.Get(ScopeKey) == "all";
    HashSet<string> AllowedProcesses => GovernanceStore.Get(ProcessesKey)
        .Split(new[] { ',', ';', '，', '；' }, StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
        .ToHashSet(StringComparer.OrdinalIgnoreCase);
    bool InScope(WinInfo w) => !IsProtected(w.Process, w.Pid) && (ObserveAll || AllowedProcesses.Contains(w.Process));
    void ScopeAll_Click(object s, RoutedEventArgs e) => SetScope("all");
    void ScopeSelected_Click(object s, RoutedEventArgs e) => SetScope("selected");
    void SetScope(string desired)
    {
        if (desired == "all" && !ObserveAll &&
            !ZeroDialog.Show(Window.GetWindow(this) ?? Application.Current.MainWindow, new DialogSpec("启用全部进程观测？",
                "AI 将可以查看现在和以后打开的普通窗口；开启窗口操作权限后，也能操作。ZERO 自身、安全窗口、密码字段仍受保护，可随时切回指定进程或紧急停止。",
                DialogKind.Warning, "启用全部观测"))) return;
        GovernanceStore.Set(ScopeKey, desired);
        RefreshScope(); RefreshStatus(); if (_section == "windows") ShowWindow();
    }
    void ToggleProcess(WinInfo w)
    {
        if (IsProtected(w.Process, w.Pid)) return;
        var names = AllowedProcesses;
        if (!names.Add(w.Process)) names.Remove(w.Process);
        GovernanceStore.Set(ProcessesKey, string.Join(",", names.OrderBy(n => n)));
        RefreshScope(); ShowWindow();
    }
    void RefreshScope()
    {
        if (!IsLoaded) return;
        ScopeText.Text = (ObserveAll ? "观测范围：全部进程（新窗口自动加入）" :
            $"观测范围：指定进程（{AllowedProcesses.Count} 个）") + " · " + ModeText;
    }


    public VisionWindow(AppSettings settings, IServiceHost? host)
    {
        InitializeComponent();
        _settings = settings;
        _host = host;
        Tasks.SetModeProvider(() => Mode);
        Tasks.Refreshed += _ => { if (_section == "health") BuildHealth(); };
        _timer.Tick += (_, _) =>
        {
            if (Window.GetWindow(this)?.IsActive == true && _section == "windows")
            {
                try
                {
                    var ws = Win32.ListWindows();
                    if (ws.Count != _all.Count || ws.Any(w => !_all.Any(old => old.Hwnd == w.Hwnd && old.Pid == w.Pid)))
                        LoadWindows();
                }
                catch (Exception ex) { AppLog.Error("视觉窗口刷新", ex); }
            }
            if ((Window.GetWindow(this)?.IsActive == true) || _lastRequests != 0) { RefreshScope(); RefreshStatus(); }
        };
        Loaded += (_, _) => { LoadWindows(); RefreshScope(); RefreshStatus(); _timer.Start(); };
        Unloaded += (_, _) => { _timer.Stop(); _shotCts?.Cancel(); };
        IsVisibleChanged += (_, _) => { if (IsVisible && IsLoaded) RefreshStatus(); };
    }

    /// <summary>授权记录对应的访问模式：服务运行中用运行的模式，否则用主界面选中的模式</summary>
    /// <summary>离屏快照 / 测试用：指定访问模式，不读设置</summary>
    public string? ModeOverride { get; set; }
    string Mode => ModeOverride ?? (_host == null ? (_settings.Mode == "full" ? "full" : "restricted")
        : (_host.IsServiceRunning ? _host.RunningFull : _host.SelectedFull) ? "full" : "restricted");
    string ModeText => Mode == "full" ? "全电脑访问" : "有限制";

    Button Btn(string text, Action onClick, bool primary = false, bool danger = false)
    {
        var b = new Button
        {
            Style = (Style)FindResource(primary ? "PrimaryButton" : "SecondaryButton"), Margin = new Thickness(0, 0, 8, 6), Padding = new Thickness(12, 5, 12, 5),
            Content = new TextBlock { Text = text, Foreground = primary ? Brushes.White : danger ? (Brush)FindResource("Red") : (Brush)FindResource("TextPrimary"), FontWeight = primary ? FontWeights.SemiBold : FontWeights.Normal },
        };
        b.Click += (_, _) => onClick();
        return b;
    }

    void Try(string what, Action a)
    {
        try { a(); AppLog.Write("视觉", what); }
        catch (Exception ex)
        {
            AppLog.Error("视觉", ex);
            ZeroDialog.Show(Window.GetWindow(this) ?? Application.Current.MainWindow, new DialogSpec($"{what}失败", ex.Message, DialogKind.Error, "好", null));
        }
    }

    // ====================== 状态、请求 ======================
    void RefreshStatus()
    {
        try
        {
            bool stop = GovernanceStore.GetBool("ui.stop");
            // 红色只给「紧急停止」；「解除紧急停止」用次要按钮（浅灰底 + 深色字 + 播放图标），不再白字绿底（对比度只有约 2.2:1）
            StopText.Text = stop ? "解除紧急停止" : "紧急停止";
            BtnStop.Style = (Style)FindResource(stop ? "SecondaryButton" : "PrimaryButton");
            BtnStop.Background = (Brush)FindResource(stop ? "ChipBg" : "Red");
            BtnStop.Padding = new Thickness(16, 8, 16, 8);
            var stopFg = stop ? (Brush)FindResource("TextPrimary") : Brushes.White;
            StopText.Foreground = stopFg;
            StopIcon.Fill = stopFg;
            StopIcon.Data = VisualTasksPanel.IconOf(stop ? "Icon.Play" : "Icon.Stop");
            System.Windows.Automation.AutomationProperties.SetName(BtnStop, stop ? "解除紧急停止" : "紧急停止");
            StopButtonState = stop ? "secondary" : "danger";
            var desk = Win32.DesktopUnavailable();
            StatusIcon.Visibility = stop ? Visibility.Visible : Visibility.Collapsed;
            StatusText.Text = (stop ? "已紧急停止：AI 的所有界面和网页操作都会被拒绝。 " : "") +
                               $"桌面：{(desk == null ? "可用" : desk)} · " +
                               (ObserveAll ? "全部进程自动观测" : $"已选 {AllowedProcesses.Count} 个进程") + $" · {ModeText}";
            StatusText.Foreground = (Brush)FindResource(stop ? "TextPrimary" : "TextSecondary");
            var reqs = GovernanceStore.Requests();
            if (reqs.Count != _lastRequests) BuildRequests(reqs);
            _lastRequests = reqs.Count;
            if (_section == "grants") LoadGrants();
            if (_section == "log") _ = LoadLogAsync();
            if (_section == "health") BuildHealth();
        }
        catch (Exception ex) { StatusText.Text = "读取状态失败：" + ex.Message; }
    }

    void BuildRequests(List<GovernanceStore.UiRequest> reqs)
    {
        RequestsHost.Children.Clear();
        int minutes = Math.Max(1, GovernanceStore.GetInt("ui.grant_minutes"));
        foreach (var r in reqs)
        {
            var g = new Grid();
            g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            var alive = Win32.Exists(r.Hwnd) && Win32.WindowPid(r.Hwnd) == r.Pid;
            g.Children.Add(new TextBlock
            {
                Text = $"AI 请求操作窗口：{r.Line}{(alive ? "" : "（窗口已关闭）")}\n授权模式：{(r.Mode == "full" ? "全电脑访问" : "有限制")}，批准后有效 {minutes} 分钟，可随时撤销。",
                FontSize = 12.5, TextWrapping = TextWrapping.Wrap, LineHeight = 20, VerticalAlignment = VerticalAlignment.Center,
            });
            var btns = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(12, 0, 0, 0) };
            var req = r;
            if (alive && !IsProtected(r.Process, r.Pid))
                btns.Children.Add(Btn("批准", () => { Try($"批准请求 {req.Id}", () => GovernanceStore.DecideRequest(req, true, minutes)); _lastRequests = -1; RefreshStatus(); }, true));
            btns.Children.Add(Btn("拒绝", () => { Try($"拒绝请求 {req.Id}", () => GovernanceStore.DecideRequest(req, false, 0)); _lastRequests = -1; RefreshStatus(); }));
            Grid.SetColumn(btns, 1);
            g.Children.Add(btns);
            RequestsHost.Children.Add(new Border
            {
                Background = (Brush)FindResource("WarnTintBg"), CornerRadius = new CornerRadius(10), Padding = new Thickness(16, 10, 10, 6),
                Margin = new Thickness(0, 0, 0, 10), Child = g,
            });
        }
    }

    /// <summary>紧急停止状态变化（页头按钮）；主窗口侧栏指示订阅它立即刷新</summary>
    public static event Action? EmergencyStopChanged;

    /// <summary>解除紧急停止前的确认（页头按钮、侧栏指示、托盘共用同一句话）</summary>
    public static bool ConfirmRelease(Window? owner) =>
        ZeroDialog.Show(owner ?? Application.Current.MainWindow, new DialogSpec("解除紧急停止？",
            "解除后 AI 按观测范围和权限设置操作，不再需要逐窗口授权。被暂停的视觉任务不会自动继续，需要在「AI 视觉任务」里逐个恢复。",
            DialogKind.Question, "解除"));

    /// <summary>托盘或侧栏改变了紧急停止状态后刷新本页</summary>
    public void RefreshAfterEmergencyStop()
    {
        _lastRequests = -1;
        RefreshStatus();
        _ = Tasks.RefreshAsync();
    }

    void Stop_Click(object s, RoutedEventArgs e)
    {
        bool stop = !GovernanceStore.GetBool("ui.stop");
        if (!stop && !ConfirmRelease(Window.GetWindow(this))) return;
        Try(stop ? "紧急停止" : "解除紧急停止", () => GovernanceStore.EmergencyStop(stop));
        EmergencyStopChanged?.Invoke();
        _lastRequests = -1;
        RefreshStatus();
        if (_section == "windows") ShowWindow();
        _ = Tasks.RefreshAsync();
    }

    // ====================== 窗口列表 ======================
    void LoadWindows()
    {
        try
        {
            var me = Environment.ProcessId;
            _all = Win32.ListWindows().OrderBy(w => w.Pid == me).ThenBy(w => w.Process).ToList();
            ApplyFilter();
        }
        catch (Exception ex) { AppLog.Error("视觉", ex); }
    }

    void ApplyFilter()
    {
        var f = FilterBox.Text.Trim();
        var list = f.Length == 0 ? _all : _all.Where(w => w.Title.Contains(f, StringComparison.OrdinalIgnoreCase) || w.Process.Contains(f, StringComparison.OrdinalIgnoreCase)).ToList();
        var keep = _win?.Hwnd;
        WinList.ItemsSource = list;
        WinList.SelectedItem = list.FirstOrDefault(w => w.Hwnd == keep);
        if (WinList.SelectedItem == null) { _win = null; ShowWindow(); }
    }

    void Filter_Changed(object s, TextChangedEventArgs e)
    {
        FilterHint.Visibility = FilterBox.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
        if (IsLoaded) ApplyFilter();
    }

    void Refresh_Click(object s, RoutedEventArgs e)
    {
        RefreshStatus();
        if (_section == "windows") { LoadWindows(); ShowWindow(); }
        _ = Tasks.RefreshAsync();
    }

    // ====================== 分区 ======================
    void Section_Click(object s, RoutedEventArgs e) => ShowSection((string)((RadioButton)s).Tag);

    /// <summary>切换分区：tasks（AI 视觉任务）/ windows / log / grants / health</summary>
    public void ShowSection(string section)
    {
        if (section is not ("tasks" or "windows" or "log" or "grants" or "health")) section = "tasks";
        _section = section;
        foreach (RadioButton rb in SectionBar.Children) rb.IsChecked = (string)rb.Tag == section;
        Tasks.Visibility = section == "tasks" ? Visibility.Visible : Visibility.Collapsed;
        WindowsSection.Visibility = section == "windows" ? Visibility.Visible : Visibility.Collapsed;
        LogSection.Visibility = section == "log" ? Visibility.Visible : Visibility.Collapsed;
        GrantsSection.Visibility = section == "grants" ? Visibility.Visible : Visibility.Collapsed;
        HealthSection.Visibility = section == "health" ? Visibility.Visible : Visibility.Collapsed;
        if (section == "windows") { LoadWindows(); ShowWindow(); }
        if (section == "log") _ = LoadLogAsync();
        if (section == "grants") { RefreshScope(); LoadGrants(); }
        if (section == "health") { BuildHealth(); _ = Tasks.RefreshAsync(); }
    }

    /// <summary>托盘通知点击：定位到对应的视觉会话</summary>
    public void SelectVisualSession(string sid)
    {
        ShowSection("tasks");
        Tasks.SelectSession(sid);
    }

    public VisualTasksPanel TasksPanel => Tasks;

    CancellationTokenSource? _logCts;
    async Task LoadLogAsync()
    {
        _logCts?.Cancel();
        var cts = _logCts = new CancellationTokenSource();
        try
        {
            var list = await Task.Run(() => GovernanceStore.UiActions(300), cts.Token);
            if (!cts.IsCancellationRequested) LogList.ItemsSource = list;
        }
        catch (OperationCanceledException) { }
        catch (Exception ex) { AppLog.Error("视觉操作记录", ex); }
    }

    void BuildHealth()
    {
        HealthHost.Children.Clear();
        void Line(string label, string value, string color = "TextPrimary")
        {
            var g = new Grid { Margin = new Thickness(0, 0, 0, 8) };
            g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(150) });
            g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            g.Children.Add(new TextBlock { Text = label, FontSize = 12, Foreground = (Brush)FindResource("TextTertiary") });
            var v = new TextBlock { Text = value, FontSize = 12.5, TextWrapping = TextWrapping.Wrap, Foreground = (Brush)FindResource(color) };
            Grid.SetColumn(v, 1);
            g.Children.Add(v);
            HealthHost.Children.Add(g);
        }
        HealthHost.Children.Add(new TextBlock { Text = "系统健康", FontSize = 15, FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 12) });
        var snap = Tasks.LastSnapshot;
        var h = snap?.Health;
        if (h is { Fresh: true })
        {
            Line("MCP 服务", $"正常 · 心跳 {h.AgeSeconds:0} 秒前 · 进程 {h.Pid}", "Green");
            Line("Helper 进程", $"{h.Helpers} 个（后台 UIA 执行，卡住会被替换）");
            Line("浏览器实例", $"{h.Browsers} 个（受控浏览器 / CDP）");
        }
        else
        {
            Line("MCP 服务", h == null ? "未知 / 等待重接（没有收到心跳：服务可能未启动）" : $"未知 / 等待重接（最后心跳 {VisualSessionStore.Fmt(h.Ts)}）", "Orange");
            Line("Helper 进程", "未知");
            Line("浏览器实例", "未知");
        }
        if (snap != null)
        {
            var st = snap.Stats;
            Line("视觉会话", $"运行 {st.Running} · 观察 {st.Observing} · 等待 {st.Waiting} · 恢复 {st.Recovering} · 疑似失联 {st.Disconnected} · 完成 {st.Completed} · 失败/取消/遗弃 {st.Failed}（24 小时）",
                 st.Disconnected > 0 ? "Orange" : "TextPrimary");
            Line("新鲜度规则", $"活动 {snap.ActiveSeconds:0} 秒内为「最近活动」，{snap.IdleSeconds:0} 秒内为「空闲/等待确认」，超过视为疑似失联");
            Line("视觉会话功能", snap.Enabled ? "已开启" : "已关闭（visual_sessions.enabled = 0）", snap.Enabled ? "TextPrimary" : "Orange");
            Line("紧急停止", snap.Stopped ? "生效中：AI 的界面和网页操作全部被拒绝" : "未启用", snap.Stopped ? "Red" : "TextPrimary");
            if (snap.Error != null) Line("数据", snap.Error, "Orange");
        }
        var desk = Win32.DesktopUnavailable();
        Line("桌面", desk == null ? "可用（截图和后台 UIA 可用）" : desk, desk == null ? "TextPrimary" : "Orange");
        Line("观测范围", (ObserveAll ? "全部进程" : $"指定进程 {AllowedProcesses.Count} 个") + " · " + ModeText);
        HealthHost.Children.Add(new TextBlock { Text = "关闭视觉工作台或主窗口不会结束 AI 任务；服务中断时，任务状态显示为「未知 / 等待重接」，恢复后自动刷新。",
                                                FontSize = 11.5, Foreground = (Brush)FindResource("TextTertiary"), TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 8, 0, 0) });
    }

    void WinList_SelectionChanged(object s, SelectionChangedEventArgs e)
    {
        if (WinList.SelectedItem is WinInfo w) { _win = w; ShowWindow(); }
    }

    void View_Click(object s, RoutedEventArgs e) { _view = (string)((RadioButton)s).Tag; ShowWindow(); }

    void ShowWindow()
    {
        ShotBox.Visibility = _view == "shot" ? Visibility.Visible : Visibility.Collapsed;
        TreeList.Visibility = _view == "tree" ? Visibility.Visible : Visibility.Collapsed;
        WinButtons.Children.Clear();
        var w = _win;
        if (w == null)
        {
            WinTitle.Text = "选择左侧的窗口";
            WinMeta.Text = "查看窗口画面和控件结构，或授权 AI 操作这个窗口";
            Shot.Source = null;
            ShotHint.Text = "";
            TreeList.ItemsSource = null;
            return;
        }
        var info = Win32.Info(w.Hwnd);
        bool alive = info != null && info.Pid == w.Pid;
        bool observable = InScope(w);
        bool prot = IsProtected(w.Process, w.Pid);
        WinTitle.Text = w.Title.Length > 0 ? w.Title : "（无标题）";
        WinMeta.Text = $"{w.Process} · PID {w.Pid} · hwnd {w.Hwnd} · 类名 {w.Class} · {(info ?? w).W}×{(info ?? w).H}" +
                       (!alive ? " · 窗口已关闭" : "") +
                       (prot ? " · 受保护" : observable ? " · AI 可观测" : " · 未加入 AI 可观测范围") +
                       (w.Minimized ? " · 最小化（截图可能不可用）" : "");
        WinMeta.Foreground = (Brush)FindResource(observable ? "Orange" : "TextSecondary");
        WinButtons.Children.Add(Btn("刷新画面", () => _ = CaptureAsync()));
        WinButtons.Children.Add(Btn("读取控件树", () => _ = LoadTree()));
        if (alive && !prot && !ObserveAll)
            WinButtons.Children.Add(Btn(observable ? "移出观测" : "加入观测",
                () => ToggleProcess(w), primary: !observable, danger: observable));
        if (_view == "shot") _ = CaptureAsync();
    }

    /// <summary>截图在后台线程完成（切换窗口时取消上一次），只把位图交给界面线程</summary>
    async Task CaptureAsync()
    {
        var w = _win;
        if (w == null) return;
        _shotCts?.Cancel();
        var cts = _shotCts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        ShotHint.Text = Shot.Source == null ? "正在截取画面…" : ShotHint.Text;
        try
        {
            var img = await Task.Run(() => Win32.Capture(w.Hwnd), cts.Token);
            if (cts.IsCancellationRequested || _win?.Hwnd != w.Hwnd) return;
            Shot.Source = Win32.ToBitmap(img);
            ShotHint.Text = w.Minimized ? "窗口最小化时可能显示缓存帧，可使用控件树查看实时状态。" : "";
        }
        catch (OperationCanceledException) { }
        catch (Exception ex)
        {
            if (_win?.Hwnd != w.Hwnd) return;
            Shot.Source = null;
            ShotHint.Text = "无法截取画面：" + ex.Message + (Win32.DesktopUnavailable() is { } d ? "\n" + d : "");
        }
    }

    async Task LoadTree()
    {
        var w = _win;
        if (w == null) return;
        if (_view != "tree") { _view = "tree"; foreach (RadioButton rb in ViewBar.Children) rb.IsChecked = (string)rb.Tag == "tree"; ShowWindow(); }
        TreeList.ItemsSource = new[] { "正在读取控件树…" };
        try
        {
            var tree = await Task.Run(() => UiaProvider.Tree(w.Hwnd, 8, 800));
            var lines = new List<string>();
            foreach (var n in tree["nodes"]!.AsArray())
            {
                var o = n!.AsObject();
                int depth = o["depth"]!.GetValue<int>();
                string s = new string(' ', depth * 2) + $"{o["path"]}  {o["type"]}" +
                           (o["name"] is { } nm ? $"  \"{nm.GetValue<string>()}\"" : "") + (o["id"] is { } id ? $"  #{id.GetValue<string>()}" : "") +
                           (o["value"] is { } v ? $"  = {v.GetValue<string>()}" : "") + (o["actions"] is { } a ? $"  [{string.Join(",", a.AsArray().Select(x => x!.GetValue<string>()))}]" : "") +
                           (o["enabled"] is { } en && !en.GetValue<bool>() ? "  (不可用)" : "");
                lines.Add(s);
            }
            if (tree["truncated"]?.GetValue<bool>() == true) lines.Add("…（已截断，只显示前 800 个元素）");
            TreeList.ItemsSource = lines;
        }
        catch (Exception ex) { TreeList.ItemsSource = new[] { "读取失败：" + ex.Message }; }
    }

    void LoadGrants()
    {
        GrantsHost.Children.Clear();
        var list = GovernanceStore.Grants(false);
        if (list.Count == 0)
            GrantsHost.Children.Add(new TextBlock { Text = "还没有授权记录", FontSize = 12.5, Foreground = (Brush)FindResource("TextTertiary"), Margin = new Thickness(4) });
        foreach (var g in list)
        {
            var row = new Grid { Margin = new Thickness(0, 0, 0, 6) };
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            row.Children.Add(new TextBlock { Text = g.Line, FontSize = 12, TextWrapping = TextWrapping.Wrap, VerticalAlignment = VerticalAlignment.Center,
                                             Foreground = (Brush)FindResource(g.Active ? "TextPrimary" : "TextTertiary") });
            if (g.Active)
            {
                var id = g.Id;
                var b = Btn("撤销", () => { Try($"撤销授权 {id}", () => GovernanceStore.RevokeGrant(id)); RefreshStatus(); }, danger: true);
                Grid.SetColumn(b, 1);
                row.Children.Add(b);
            }
            GrantsHost.Children.Add(row);
        }
    }

    // ====================== 窗口按钮 / 调试截图 ======================

    public void SelectFirstForPreview(string? titleContains = null)
    {
        ShowSection("windows");
        var w = WinList.Items.OfType<WinInfo>().FirstOrDefault(x => titleContains == null || x.Title.Contains(titleContains, StringComparison.OrdinalIgnoreCase));
        if (w != null) WinList.SelectedItem = w;
    }

    /// <summary>测试导出：页头紧急停止按钮当前样式（danger = 红底白字；secondary = 解除用的次要按钮）</summary>
    public string StopButtonState { get; private set; } = "danger";

    public void SaveSnapshot(string path)
    {
        var root = (FrameworkElement)Content;
        int w = (int)(root.ActualWidth + root.Margin.Left + root.Margin.Right);
        int h = (int)(root.ActualHeight + root.Margin.Top + root.Margin.Bottom);
        SaveOpaquePng(root, w, h, (Brush)FindResource("WindowBg"), path);
    }

    /// <summary>快照：先铺窗口底色再画界面，PNG 四周不留透明区域（2 倍分辨率）</summary>
    public static void SaveOpaquePng(Visual root, int w, int h, Brush background, string path)
    {
        w = Math.Max(1, w); h = Math.Max(1, h);
        var ui = new System.Windows.Media.Imaging.RenderTargetBitmap(w * 2, h * 2, 192, 192, PixelFormats.Pbgra32);
        ui.Render(root);
        var dv = new DrawingVisual();
        using (var dc = dv.RenderOpen())
        {
            dc.DrawRectangle(background, null, new Rect(0, 0, w, h));
            dc.DrawImage(ui, new Rect(0, 0, w, h));
        }
        var bmp = new System.Windows.Media.Imaging.RenderTargetBitmap(w * 2, h * 2, 192, 192, PixelFormats.Pbgra32);
        bmp.Render(dv);
        var enc = new System.Windows.Media.Imaging.PngBitmapEncoder();
        enc.Frames.Add(System.Windows.Media.Imaging.BitmapFrame.Create(bmp));
        using var fs = System.IO.File.Create(path);
        enc.Save(fs);
    }

    public void ApplySizeTier(string tier, double listCol, double visionList, double shotMin, double gap)
    {
        if (ListCol != null) ListCol.Width = new GridLength(visionList);
        if (ShotBox != null) ShotBox.MinHeight = shotMin;
        if (ListGap != null) ListGap.Width = new GridLength(gap);
        Tasks?.ApplySizeTier(listCol, gap, shotMin);
    }
}
