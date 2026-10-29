using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Documents;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Shapes;
using System.Windows.Threading;
using ZERO.Services;
using Forms = System.Windows.Forms;

namespace ZERO;

/// <summary>联调：设置、会话、任务看板。写操作只把意图写入治理库，不在界面线程启动 git 或 grok。</summary>
public partial class LiantiaoWindow : UserControl, ISizeTierAware
{
    readonly AppSettings _settings;
    readonly Action? _emergency;
    readonly Action? _statusChanged;
    readonly DispatcherTimer _timer;
    readonly TextBlock[] _digits;

    string _tab = "settings";
    string _tier = "size-m";
    bool _compact;
    bool _loading;
    bool _passBusy;
    int _tick;
    int _parallel = 2;
    int _sessionMinutes = 120;
    string _workroot = "";
    string? _pass;
    DateTime? _passExp;
    double _passTotalSec = 1;
    LiantiaoSession? _current;
    string? _boardSession;
    string? _taskId;
    string? _preferTask;

    static readonly (string Key, string Name)[] CheckSpec =
    {
        ("grok_exe", "找到 Grok Build"),
        ("grok_login", "本地 Grok Build 已登录"),
        ("proxy", "代理连通"),
        ("mini_task", "最小任务执行并写回"),
        ("fetch_back", "网页端可取回结果"),
    };
    static readonly string[] CheckMarks = { "①", "②", "③", "④", "⑤" };
    static readonly (string Key, string Label)[] DispatcherOptions = { ("grok_bot", "Grok Bot（网页端）") };
    static readonly (string Key, string Label)[] ExecutorOptions = { ("grok_build", "Grok Build（本地 agent）") };

    public LiantiaoWindow(AppSettings settings, Action? emergencyStopped = null, Action? statusChanged = null)
    {
        InitializeComponent();
        _settings = settings;
        _emergency = emergencyStopped;
        _statusChanged = statusChanged;
        _digits = new[] { Digit0, Digit1, Digit2, Digit3, Digit4, Digit5 };
        _timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
        _timer.Tick += (_, _) => OnTick();
        CodeTrack.SizeChanged += (_, _) => TickPass();
        SessTrack.SizeChanged += (_, _) => TickRemain();
        BoardScroll.SizeChanged += (_, _) => FitBoard();
        Loaded += (_, _) => { _timer.Start(); Reload(); };
        Unloaded += (_, _) => { _timer.Stop(); ClearPasscode(); };
        IsVisibleChanged += (_, _) =>
        {
            if (!IsLoaded) return;
            if (IsVisible) { _timer.Start(); Reload(); }
            else { _timer.Stop(); ClearPasscode(); }
        };
        ApplySizeTier("size-m", 300, 280, 360, 16);
    }

    public void SelectTab(string tag)
    {
        string next = tag is "session" or "board" ? tag : "settings";
        if (_tab == "settings" && next != "settings") ClearPasscode();
        _tab = next;
        TabSettings.IsChecked = _tab == "settings";
        TabSession.IsChecked = _tab == "session";
        TabBoard.IsChecked = _tab == "board";
        Hint("");
        if (IsLoaded) Reload();
    }

    /// <summary>离屏快照：打开看板后选中这个任务。</summary>
    public void SnapshotSelectTask(string? id)
    {
        _preferTask = string.IsNullOrWhiteSpace(id) ? null : id.Trim();
        if (IsLoaded && _tab == "board") ReloadBoard();
    }

    public void ApplySizeTier(string tier, double listCol, double visionList, double shotMin, double gap)
    {
        _tier = string.IsNullOrEmpty(tier) ? "size-m" : tier;
        _compact = _tier == "size-s";
        bool stack = _compact;
        PlacePair(SetColL, SetGap, SetColR, SetRight, stack, gap);
        PlacePair(SesColL, SesGap, SesColR, SesRight, stack, gap);
        PlaceBoard(stack, gap);
        foreach (var b in Digits.Children.OfType<Border>())
        {
            b.Width = _compact ? 34 : 40;
            b.Height = _compact ? 44 : 50;
        }
        FitBoard();
        if (IsLoaded && _tab == "board") ReloadBoard();
    }

    static void PlacePair(ColumnDefinition left, ColumnDefinition gapCol, ColumnDefinition right, FrameworkElement second, bool stack, double gap)
    {
        left.Width = new GridLength(1, GridUnitType.Star);
        if (stack)
        {
            gapCol.Width = new GridLength(0);
            right.Width = new GridLength(0);
            Grid.SetColumn(second, 0);
            Grid.SetRow(second, 1);
            second.Margin = new Thickness(0, gap, 0, 0);
        }
        else
        {
            gapCol.Width = new GridLength(gap);
            right.Width = new GridLength(1, GridUnitType.Star);
            Grid.SetColumn(second, 2);
            Grid.SetRow(second, 0);
            second.Margin = new Thickness(0);
        }
    }

    void PlaceBoard(bool stack, double gap)
    {
        BdRow0.Height = stack ? GridLength.Auto : new GridLength(1, GridUnitType.Star);
        BdRow2.Height = stack ? GridLength.Auto : new GridLength(0);
        BdTasks.Margin = new Thickness(0, 0, 0, gap);
        if (stack)
        {
            BdColL.Width = new GridLength(1, GridUnitType.Star);
            BdGap.Width = new GridLength(0);
            BdColR.Width = new GridLength(0);
            Put(BdTasks, 0, 0, 1, 1);
            Put(BdDetail, 1, 0, 1, 1);
            Put(BdRej, 2, 0, 1, 1);
            BdDetail.Margin = new Thickness(0, 0, 0, gap);
            BdRej.Margin = new Thickness(0);
        }
        else
        {
            BdColL.Width = new GridLength(1.3, GridUnitType.Star);
            BdGap.Width = new GridLength(gap);
            BdColR.Width = new GridLength(1, GridUnitType.Star);
            Put(BdTasks, 0, 0, 1, 1);
            Put(BdRej, 1, 0, 1, 1);
            Put(BdDetail, 0, 2, 2, 1);
            BdDetail.Margin = new Thickness(0);
            BdRej.Margin = new Thickness(0);
        }
    }

    static void Put(FrameworkElement el, int row, int col, int rowSpan, int colSpan)
    {
        Grid.SetRow(el, row);
        Grid.SetColumn(el, col);
        Grid.SetRowSpan(el, rowSpan);
        Grid.SetColumnSpan(el, colSpan);
    }

    void FitBoard()
    {
        if (BoardGrid == null || BoardScroll == null) return;
        BoardGrid.MinHeight = _compact ? 0 : Math.Max(0, BoardScroll.ViewportHeight);
    }

    void Tab_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not RadioButton rb || rb.Tag is not string tag) return;
        if (tag == _tab) return;
        if (_tab == "settings") ClearPasscode();
        _tab = tag;
        Hint("");
        Reload();
    }

    void OnTick()
    {
        _tick++;
        if (_tab == "settings") TickPass();
        else if (_tab == "session") TickRemain();
        if (_tick % 2 != 0 || !IsVisible) return;
        try
        {
            if (_tab == "session") ReloadSession();
            else if (_tab == "board") ReloadBoard();
            _statusChanged?.Invoke();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
        }
    }

    void Reload()
    {
        ShowPanels();
        try
        {
            ReloadHead();
            if (_tab == "settings") LoadSettings();
            else if (_tab == "session") ReloadSession();
            else ReloadBoard();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("读取联调数据失败。");
        }
    }

    void ShowPanels()
    {
        PanelSettings.Visibility = _tab == "settings" ? Visibility.Visible : Visibility.Collapsed;
        PanelSession.Visibility = _tab == "session" ? Visibility.Visible : Visibility.Collapsed;
        PanelBoard.Visibility = _tab == "board" ? Visibility.Visible : Visibility.Collapsed;
    }

    void Hint(string text)
    {
        PageHint.Text = text ?? "";
        PageHint.Visibility = PageHint.Text.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
    }

    void Patch(Func<LiantiaoSettings, LiantiaoSettings> edit)
    {
        try
        {
            LiantiaoStore.Save(edit(LiantiaoStore.Settings()));
            ReloadHead();
            _statusChanged?.Invoke();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("设置没有写入。");
            throw;
        }
    }

    // ====================== 设置 ======================

    void LoadSettings()
    {
        var s = LiantiaoStore.Settings();
        _loading = true;
        try
        {
            MasterSwitch.IsChecked = s.Enabled;
            ApplyMasterVisual(s.Enabled);
            FillParty(DispatcherBox, DispatcherOptions, s.Dispatcher);
            FillParty(ExecutorBox, ExecutorOptions, s.Executor);
            _parallel = s.MaxParallel;
            _sessionMinutes = s.SessionMinutes;
            _workroot = s.Workroot ?? "";
            ParValue.Text = _parallel + " 个";
            DurValue.Text = FormatMinutes(_sessionMinutes);
            ShowRoot();
            SyncStepButtons();
            PassNote.Text = "把协调码告诉网页端 AI 才能绑定会话，用一次即作废。协调码 "
                + s.PasscodeMinutes.ToString(CultureInfo.InvariantCulture)
                + " 分钟内有效，过期后本页不再显示。";
        }
        finally { _loading = false; }
        PaintPass();
    }

    void ApplyMasterVisual(bool on)
    {
        MasterSub.Text = on
            ? "已开启：网页端 AI 说出正确协调码并完成接收探测后，才能派活"
            : "已关闭：所有联调工具一律拒绝调用";
        MasterHint.Foreground = on ? Res("TextTertiary") : Freeze("#8A5300");
        MasterHint.FontWeight = on ? FontWeights.Normal : FontWeights.SemiBold;
    }

    void Master_Changed(object sender, RoutedEventArgs e)
    {
        if (_loading) return;
        bool on = MasterSwitch.IsChecked == true;
        if (!on)
        {
            bool ok = ZeroDialog.Show(Window.GetWindow(this), new DialogSpec(
                "关闭联调？",
                "关闭后所有联调工具一律拒绝调用，进行中的会话立即中断。",
                DialogKind.Danger, "关闭", "取消"));
            if (!ok)
            {
                _loading = true;
                MasterSwitch.IsChecked = true;
                _loading = false;
                return;
            }
        }
        try { Patch(s => s with { Enabled = on }); }
        catch (Exception) { LoadSettings(); return; }
        ApplyMasterVisual(on);
        AppLog.Write("联调", on ? "总开关已打开" : "总开关已关闭");
    }

    void Dispatcher_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_loading || DispatcherBox.SelectedItem is not PartyItem item) return;
        try { Patch(s => s with { Dispatcher = item.Key }); }
        catch (Exception) { LoadSettings(); }
    }

    void Executor_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_loading || ExecutorBox.SelectedItem is not PartyItem item) return;
        try { Patch(s => s with { Executor = item.Key }); }
        catch (Exception) { LoadSettings(); }
    }

    static void FillParty(ComboBox box, (string Key, string Label)[] options, string current)
    {
        var items = options.Select(o => new PartyItem(o.Key, o.Label)).ToList();
        if (items.All(i => i.Key != current) && !string.IsNullOrWhiteSpace(current))
            items.Add(new PartyItem(current, current));
        box.ItemsSource = items;
        box.SelectedItem = items.FirstOrDefault(i => i.Key == current) ?? items[0];
    }

    void ParMinus_Click(object sender, RoutedEventArgs e) => StepParallel(-1);
    void ParPlus_Click(object sender, RoutedEventArgs e) => StepParallel(1);
    void DurMinus_Click(object sender, RoutedEventArgs e) => StepSession(-1);
    void DurPlus_Click(object sender, RoutedEventArgs e) => StepSession(1);

    void StepParallel(int dir)
    {
        int next = Math.Clamp(_parallel + dir, 1, 8);
        if (next == _parallel) return;
        _parallel = next;
        ParValue.Text = _parallel + " 个";
        SyncStepButtons();
        try { Patch(s => s with { MaxParallel = next }); }
        catch (Exception) { LoadSettings(); }
    }

    void StepSession(int dir)
    {
        int cur = _sessionMinutes;
        int next = cur % 30 == 0 ? cur + dir * 30 : dir > 0 ? (cur / 30 + 1) * 30 : (cur / 30) * 30;
        next = Math.Clamp(next, 30, 720);
        if (next == cur) return;
        _sessionMinutes = next;
        DurValue.Text = FormatMinutes(next);
        SyncStepButtons();
        try { Patch(s => s with { SessionMinutes = next }); }
        catch (Exception) { LoadSettings(); }
    }

    void SyncStepButtons()
    {
        ParMinus.IsEnabled = _parallel > 1;
        ParPlus.IsEnabled = _parallel < 8;
        DurMinus.IsEnabled = _sessionMinutes > 30;
        DurPlus.IsEnabled = _sessionMinutes < 720;
    }

    void Browse_Click(object sender, RoutedEventArgs e)
    {
        using var dlg = new Forms.FolderBrowserDialog
        {
            Description = "选择联调工作根目录",
            UseDescriptionForTitle = true,
            SelectedPath = Directory.Exists(_workroot) ? _workroot
                : Directory.Exists(_settings.Workspace) ? _settings.Workspace : "",
            ShowNewFolderButton = true,
        };
        if (dlg.ShowDialog() != Forms.DialogResult.OK) return;
        SetWorkroot(dlg.SelectedPath);
    }

    void ClearRoot_Click(object sender, RoutedEventArgs e) => SetWorkroot("");

    void ShowRoot()
    {
        WorkRoot.Text = _workroot;
        WorkRoot.ToolTip = _workroot.Length == 0 ? "留空则使用 MCP 工作区" : _workroot;
        ClearRootBtn.IsEnabled = _workroot.Length > 0;
    }

    void SetWorkroot(string path)
    {
        _workroot = (path ?? "").Trim();
        ShowRoot();
        try { Patch(s => s with { Workroot = _workroot }); }
        catch (Exception) { LoadSettings(); }
    }

    async void Regen_Click(object sender, RoutedEventArgs e)
    {
        if (_passBusy || _tab != "settings") return;
        _passBusy = true;
        RegenBtn.IsEnabled = false;
        try
        {
            // 明文只留在本页字段里。切走、隐藏或过期后丢掉，不写日志。
            var got = await Task.Run(LiantiaoStore.NewPasscode);
            if (!IsLoaded || _tab != "settings" || !IsVisible) return;
            _pass = got.code;
            _passExp = got.expires;
            _passTotalSec = Math.Max(1, (got.expires - DateTime.Now).TotalSeconds);
            PaintPass();
            AppLog.Write("联调", "已生成新的协调码");
            Hint("");
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("协调码生成失败。");
        }
        finally
        {
            _passBusy = false;
            if (RegenBtn != null) RegenBtn.IsEnabled = true;
        }
    }

    void ClearPasscode()
    {
        _pass = null;
        _passExp = null;
        if (Digit0 != null) PaintPass();
    }

    void PaintPass()
    {
        bool show = _pass is { Length: 6 } && _passExp is DateTime exp && exp > DateTime.Now;
        if (!show) { _pass = null; _passExp = null; }
        for (int i = 0; i < _digits.Length; i++)
        {
            _digits[i].Text = show ? _pass![i].ToString() : "–";
            _digits[i].Foreground = show ? Res("TextPrimary") : Res("TextTertiary");
        }
        if (!show)
        {
            PassLeft.Text = "——:——";
            CodeBar.Width = 0;
        }
        else TickPass();
    }

    void TickPass()
    {
        if (_pass == null || _passExp == null || CodeTrack == null) return;
        var left = _passExp.Value - DateTime.Now;
        if (left <= TimeSpan.Zero)
        {
            ClearPasscode();
            Hint("口令已过期，请重新生成。");
            return;
        }
        PassLeft.Text = $"{(int)left.TotalMinutes:00}:{left.Seconds:00}";
        double track = CodeTrack.ActualWidth;
        CodeBar.Width = track <= 0 ? 0 : Math.Max(0, track * left.TotalSeconds / _passTotalSec);
    }

    // ====================== 会话 ======================

    void ReloadSession()
    {
        _current = LiantiaoStore.CurrentSession();
        var tasks = _current == null ? new List<LiantiaoTask>() : LiantiaoStore.Tasks(_current.Id);
        PaintSession(tasks);
        PaintChecks(tasks);
        PaintHistory();
        PaintStop();
    }

    void PaintSession(List<LiantiaoTask> tasks)
    {
        var s = _current;
        bool live = s != null && s.State is "checking" or "active" or "check_failed";
        SessEmpty.Visibility = live ? Visibility.Collapsed : Visibility.Visible;
        SessBody.Visibility = live ? Visibility.Visible : Visibility.Collapsed;
        BtnClose.IsEnabled = live;
        BtnExtend.IsEnabled = live && s!.State is "awaiting_bind" or "awaiting_confirm" or "checking" or "active" or "check_failed";
        if (!live)
        {
            SessChip.Text = "无会话";
            SessChip.Foreground = Res("TextSecondary");
            SessChipBorder.Background = Res("ChipBg");
            SessBar.Width = 0;
            return;
        }
        SessId.Text = s!.Id;
        SessDispatcher.Text = ConnLine(s);
        SessExecutor.Text = PartyName(s.Executor, null);
        SessOpened.Text = s.OpenedAt > 0 ? s.OpenedLocal.ToString("yyyy-MM-dd HH:mm:ss") : "—";
        SessTasks.Text = CountLine(tasks);
        PaintSessChip(s);
        TickRemain();
    }

    void PaintSessChip(LiantiaoSession s)
    {
        var (text, kind) = s.State switch
        {
            "active" => ("● 进行中", "on"),
            "awaiting_bind" => ("● 待绑定协调码", "int"),
            "awaiting_confirm" => ("● 待确认放行", "int"),
            "checking" => ("● 自检中", "int"),
            "check_failed" => ("自检未通过", "fail"),
            _ => (s.StateLabel, "q"),
        };
        var (bg, fg) = KindColors(kind);
        SessChip.Text = text;
        SessChip.Foreground = fg;
        SessChipBorder.Background = bg;
    }

    void TickRemain()
    {
        if (_current == null || SessTrack == null || SessBody.Visibility != Visibility.Visible) return;
        var total = _current.ExpiresLocal - _current.OpenedLocal;
        if (total < TimeSpan.Zero) total = TimeSpan.Zero;
        var left = _current.ExpiresLocal - DateTime.Now;
        if (left < TimeSpan.Zero) left = TimeSpan.Zero;
        SessLeft.Text = Hms(left);
        SessTotal.Text = " / " + Hms(total);
        double span = total.TotalSeconds;
        double frac = span <= 0 ? 0 : 1 - left.TotalSeconds / span;
        double w = SessTrack.ActualWidth;
        SessBar.Width = w <= 0 ? 0 : Math.Max(0, w * Math.Clamp(frac, 0, 1));
    }

    void PaintChecks(List<LiantiaoTask> tasks)
    {
        CheckHost.Children.Clear();
        var s = _current;
        var map = new Dictionary<string, LiantiaoCheck>();
        if (s != null)
            foreach (var c in s.Checks)
                if (!map.ContainsKey(c.Key)) map[c.Key] = c;
        bool waitAll = s is { RecheckRequested: true };
        for (int i = 0; i < CheckSpec.Length; i++)
        {
            var spec = CheckSpec[i];
            map.TryGetValue(spec.Key, out var item);
            string name = item != null && item.Name.Length > 0 ? item.Name : spec.Name;
            bool? ok = waitAll || item == null ? null : item.Ok;
            string detail = ok switch
            {
                false => JoinReason(item!),
                true => item!.Reason.Length > 0 ? item.Reason : "通过",
                _ => s?.State == "checking" || waitAll ? "检查中…" : "尚未检查",
            };
            CheckHost.Children.Add(CheckRow(CheckMarks[i], name, ok, detail));
        }
        PaintBanner(s, map);
        CheckMeta.Text = CheckMetaLine(s, tasks);
        bool can = s != null && s.State is "checking" or "check_failed" && !s.RecheckRequested;
        BtnRecheck.IsEnabled = can;
        BtnRecheck.Content = waitAll ? "正在自检…" : "重新自检";
    }

    void PaintBanner(LiantiaoSession? s, Dictionary<string, LiantiaoCheck> map)
    {
        bool anyFail = map.Values.Any(c => !c.Ok);
        bool allOk = CheckSpec.All(spec => map.TryGetValue(spec.Key, out var c) && c.Ok);
        string text;
        string bg;
        string fg;
        if (s == null)
        {
            text = "还没有会话。开启后会先跑这五项，全部通过才放行。";
            bg = "#F7F7F9"; fg = "#6E6E73";
        }
        else if (s.RecheckRequested || (s.State == "checking" && map.Count == 0))
        {
            text = "正在自检，通过后才会放行。";
            bg = "#EFF3FA"; fg = "#2B4A7A";
        }
        else if (anyFail || s.State == "check_failed")
        {
            text = "自检未通过，联调未放行。";
            bg = "#FDECEC"; fg = "#9B1C14";
        }
        else if (allOk && s.State == "active")
        {
            text = "五项全部通过，已放行。";
            bg = "#E7F7EC"; fg = "#1E6B34";
        }
        else if (s.State == "checking")
        {
            text = "正在自检，通过后才会放行。";
            bg = "#EFF3FA"; fg = "#2B4A7A";
        }
        else
        {
            CheckBanner.Visibility = Visibility.Collapsed;
            return;
        }
        CheckBanner.Visibility = Visibility.Visible;
        CheckBanner.Background = Freeze(bg);
        CheckBannerText.Foreground = Freeze(fg);
        CheckBannerText.Text = text;
    }

    static string CheckMetaLine(LiantiaoSession? s, List<LiantiaoTask> tasks)
    {
        if (s == null || (s.CheckedAt <= 0 && s.Checks.Count == 0)) return "尚未自检";
        string when = s.CheckedAt > 0 ? MemoryStore.ToLocal(s.CheckedAt).ToString("HH:mm:ss") : "—";
        var self = tasks.LastOrDefault(t => t.IsSelfcheck);
        string dur = self?.DurationSec is double sec && sec > 0
            ? DurationText(sec)
            : s.Checks.Sum(c => Math.Max(0, c.Ms)) is int ms && ms > 0 ? DurationText(ms / 1000.0) : "—";
        string cost = self?.CostUsd is double usd ? Money(usd) : "—";
        return $"上次自检 {when} · 用时 {dur} · 花费 {cost}";
    }

    void PaintHistory()
    {
        HistoryHost.Children.Clear();
        string? currentId = _current?.Id;
        List<LiantiaoSession> rows;
        Dictionary<string, int> counts;
        try
        {
            rows = LiantiaoStore.Sessions(40);
            counts = LiantiaoStore.FormalTaskCounts();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            HistoryEmpty.Visibility = Visibility.Visible;
            HistoryEmpty.Text = "历史会话读取失败";
            return;
        }
        var list = rows.Where(s => s.Id != currentId && s.State is "closed" or "expired" or "check_failed" or "stopped").Take(30).ToList();
        HistoryEmpty.Visibility = list.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        HistoryEmpty.Text = "还没有历史会话";
        foreach (var s in list)
        {
            counts.TryGetValue(s.Id, out int n);
            string why = HistoryWhy(s);
            var when = s.ClosedLocal ?? (s.OpenedAt > 0 ? s.OpenedLocal : (DateTime?)null);
            HistoryHost.Children.Add(HistoryRow(s, why, n, when));
        }
    }

    static string HistoryWhy(LiantiaoSession s)
    {
        if (s.State == "check_failed")
        {
            var bad = s.Checks.FirstOrDefault(c => !c.Ok && c.Reason.Length > 0);
            if (bad != null) return bad.Reason;
            return "自检未通过";
        }
        if (!string.IsNullOrWhiteSpace(s.CloseReason)) return s.CloseReason;
        return s.StateLabel;
    }

    UIElement HistoryRow(LiantiaoSession s, string why, int tasks, DateTime? when)
    {
        string kind = s.State switch
        {
            "check_failed" or "stopped" => "fail",
            "expired" => "int",
            _ => "q",
        };
        var g = new Grid { Margin = new Thickness(0, 6, 0, 6) };
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        var id = Mono(s.Id, 12.5);
        var chip = Chip(s.StateLabel, kind);
        chip.Margin = new Thickness(8, 0, 8, 0);
        var reason = new TextBlock
        {
            Text = why + " · " + tasks.ToString(CultureInfo.InvariantCulture) + " 个任务",
            FontSize = 12.5, Foreground = Res("TextSecondary"),
            TextWrapping = TextWrapping.Wrap, VerticalAlignment = VerticalAlignment.Center,
        };
        var time = Mono(when?.ToString("MM-dd HH:mm") ?? "", 11.5);
        time.Foreground = Res("TextTertiary");
        time.Margin = new Thickness(8, 0, 0, 0);
        Grid.SetColumn(chip, 1);
        Grid.SetColumn(reason, 2);
        Grid.SetColumn(time, 3);
        g.Children.Add(id);
        g.Children.Add(chip);
        g.Children.Add(reason);
        g.Children.Add(time);
        return new Border
        {
            BorderBrush = Freeze("#F0F0F3"), BorderThickness = new Thickness(0, 0, 0, 1),
            Padding = new Thickness(0, 2, 0, 2), Child = g,
        };
    }

    void Close_Click(object sender, RoutedEventArgs e)
    {
        var s = _current;
        if (s == null) return;
        if (!ZeroDialog.Show(Window.GetWindow(this), new DialogSpec(
            "关闭会话？",
            "关闭会话 " + s.Id + "？未完成的任务将标记为「中断」。",
            DialogKind.Danger, "关闭会话", "取消"))) return;
        try
        {
            bool ok = LiantiaoStore.CloseSession(s.Id, "手动关闭");
            AppLog.Write("联调", ok ? "已请求关闭会话 " + s.Id : "关闭会话未写入 " + s.Id);
            Hint(ok ? "已请求关闭。未完成的任务会在巡检时标为中断。" : "这个会话现在不能关闭。");
            ReloadSession();
            ReloadHead();
            _statusChanged?.Invoke();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("关闭会话失败。");
        }
    }

    void Stop_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            GovernanceStore.EmergencyStop(true);
            AppLog.Write("联调", "会话页：紧急停止");
            _emergency?.Invoke();
            PaintStop();
            Hint("已紧急停止。进行中的联调会话会在巡检时结束。");
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("紧急停止失败。");
        }
    }

    void Extend_Click(object sender, RoutedEventArgs e)
    {
        var s = _current;
        if (s == null) return;
        try
        {
            bool ok = LiantiaoStore.RequestExtend(s.Id, 30);
            AppLog.Write("联调", ok ? "已请求延长会话 " + s.Id : "延长会话未写入 " + s.Id);
            Hint(ok ? "已请求延长 30 分钟，总时长不超过 12 小时。" : "这个会话现在不能延长。");
            ReloadSession();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("延长会话失败。");
        }
    }

    void Recheck_Click(object sender, RoutedEventArgs e)
    {
        var s = _current;
        if (s == null) return;
        try
        {
            bool ok = LiantiaoStore.RequestRecheck(s.Id);
            AppLog.Write("联调", ok ? "已请求重新自检 " + s.Id : "重新自检未写入 " + s.Id);
            Hint(ok ? "已请求重新自检。五项都通过后才会放行。" : "这个会话现在不能重新自检。");
            ReloadSession();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("重新自检失败。");
        }
    }

    void PaintStop()
    {
        bool on = false;
        try { on = GovernanceStore.GetBool("ui.stop"); } catch (Exception ex) { AppLog.Error("联调", ex); }
        BtnStop.Content = on ? "紧急停止生效中" : "■ 紧急停止";
    }

    // ====================== 看板 ======================

    void ReloadBoard()
    {
        var sessions = LiantiaoStore.Sessions(40);
        var cur = LiantiaoStore.CurrentSession();
        string? keep = _boardSession;
        _loading = true;
        try
        {
            var items = sessions.Select(s => new SessPick(s.Id, s.Id + " · " + s.StateLabel)).ToList();
            SessionPick.ItemsSource = items;
            var pick = items.FirstOrDefault(i => i.Id == keep)
                       ?? items.FirstOrDefault(i => i.Id == cur?.Id)
                       ?? items.FirstOrDefault();
            SessionPick.SelectedItem = pick;
            _boardSession = pick?.Id;
        }
        finally { _loading = false; }
        PaintTasks();
        PaintRejections();
    }

    void SessionPick_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_loading || SessionPick.SelectedItem is not SessPick pick) return;
        if (pick.Id == _boardSession) return;
        _boardSession = pick.Id;
        _taskId = null;
        PaintTasks();
        PaintRejections();
    }

    void PaintTasks()
    {
        double y = TaskScroll.VerticalOffset;
        TaskHost.Children.Clear();
        TaskHead.Children.Clear();
        TaskHead.Children.Add(TaskHeader());
        if (string.IsNullOrEmpty(_boardSession))
        {
            TaskCaption.Text = "没有会话";
            TaskHost.Children.Add(Muted("还没有联调会话"));
            _taskId = null;
            ShowDetail(null);
            return;
        }
        var tasks = LiantiaoStore.Tasks(_boardSession);
        TaskCaption.Text = "会话 " + _boardSession + " 的任务";
        if (!string.IsNullOrEmpty(_preferTask) && tasks.Any(t => t.Id == _preferTask))
            _taskId = _preferTask;
        _preferTask = null;
        if (tasks.All(t => t.Id != _taskId))
            _taskId = tasks.FirstOrDefault(t => !t.IsSelfcheck)?.Id ?? tasks.FirstOrDefault()?.Id;
        if (tasks.Count == 0) TaskHost.Children.Add(Muted("这个会话还没有任务"));
        foreach (var t in tasks) TaskHost.Children.Add(TaskRow(t));
        var fresh = string.IsNullOrEmpty(_taskId) ? null : LiantiaoStore.Task(_taskId);
        ShowDetail(fresh);
        TaskScroll.ScrollToVerticalOffset(y);
    }

    UIElement TaskHeader()
    {
        var g = RowGrid();
        int col = 0;
        AddCell(g, Header("任务"), col++);
        AddCell(g, Header("状态"), col++);
        if (!_compact) AddCell(g, Header("派单方 → 执行方"), col++);
        AddCell(g, Header("用时"), col++);
        AddCell(g, Header("花费"), col);
        return new Border { BorderBrush = Res("CardBorder"), BorderThickness = new Thickness(0, 0, 0, 1), Padding = new Thickness(4, 2, 4, 6), Child = g };
    }

    UIElement TaskRow(LiantiaoTask t)
    {
        bool sel = t.Id == _taskId;
        var g = RowGrid();
        int col = 0;
        var title = new TextBlock { TextWrapping = TextWrapping.Wrap, FontSize = 12.5, VerticalAlignment = VerticalAlignment.Center };
        title.Inlines.Add(new Run(t.Id + " ") { FontFamily = Mono(), FontSize = 11.5, Foreground = Res("TextTertiary") });
        title.Inlines.Add(new Run(string.IsNullOrWhiteSpace(t.Title) ? "（无标题）" : t.Title));
        var titleWrap = new WrapPanel { Orientation = Orientation.Horizontal };
        titleWrap.Children.Add(title);
        if (t.IsSelfcheck)
        {
            var tag = Chip("自检", "self");
            tag.Margin = new Thickness(6, 2, 0, 0);
            titleWrap.Children.Add(tag);
        }
        AddCell(g, titleWrap, col++);
        var state = Chip(t.StateLabel, t.IsSelfcheck ? "self" : StateKind(t.State));
        state.HorizontalAlignment = HorizontalAlignment.Left;
        AddCell(g, state, col++);
        if (!_compact)
        {
            string from = PartyName(t.Dispatcher, t.DispatcherDisplay);
            string to = PartyName(t.Executor, null);
            var flow = new TextBlock
            {
                Text = ShortParty(from) + " → " + ShortParty(to),
                FontSize = 11.5, Foreground = Res("TextSecondary"),
                VerticalAlignment = VerticalAlignment.Center,
                ToolTip = from + " → " + to,
            };
            AddCell(g, flow, col++);
        }
        AddCell(g, Mono(DurationText(t.DurationSec), 12), col++);
        AddCell(g, Mono(Money(t.CostUsd), 12), col);
        var row = new Border
        {
            Background = sel ? Freeze("#E6F0FF") : Brushes.Transparent,
            CornerRadius = new CornerRadius(8),
            Padding = new Thickness(4, 7, 4, 7),
            Cursor = Cursors.Hand,
            Opacity = t.IsSelfcheck ? 0.55 : 1,
            Child = g,
            ToolTip = t.IsSelfcheck ? "自检任务，不计入汇总" : t.Title,
        };
        row.MouseEnter += (_, _) => { if (t.Id != _taskId) row.Background = Freeze("#F2F2F5"); };
        row.MouseLeave += (_, _) => { if (t.Id != _taskId) row.Background = Brushes.Transparent; };
        row.MouseLeftButtonUp += (_, _) =>
        {
            _taskId = t.Id;
            PaintTasks();
        };
        return row;
    }

    Grid RowGrid()
    {
        var g = new Grid();
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star), MinWidth = 72 });
        g.ColumnDefinitions.Add(Shared(72, "ltState"));
        if (!_compact) g.ColumnDefinitions.Add(Shared(108, "ltFlow"));
        g.ColumnDefinitions.Add(Shared(72, "ltDur"));
        g.ColumnDefinitions.Add(Shared(64, "ltCost"));
        return g;
    }

    static ColumnDefinition Shared(double min, string group) => new()
    {
        Width = GridLength.Auto, MinWidth = min, SharedSizeGroup = group,
    };

    static void AddCell(Grid g, UIElement el, int col)
    {
        Grid.SetColumn(el, col);
        if (el is FrameworkElement fe) fe.VerticalAlignment = VerticalAlignment.Center;
        g.Children.Add(el);
    }

    void ShowDetail(LiantiaoTask? t)
    {
        double y = DetailScroll.VerticalOffset;
        DetailHost.Children.Clear();
        if (t == null)
        {
            DetailHost.Children.Add(Muted("点击左侧任务查看详情"));
            return;
        }
        var head = new WrapPanel { Margin = new Thickness(0, 0, 0, 12) };
        var id = Mono(t.Id, 13);
        id.FontWeight = FontWeights.SemiBold;
        id.Margin = new Thickness(0, 0, 8, 4);
        head.Children.Add(id);
        head.Children.Add(new TextBlock
        {
            Text = string.IsNullOrWhiteSpace(t.Title) ? "（无标题）" : t.Title,
            FontWeight = FontWeights.SemiBold, FontSize = 14, TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 0, 8, 4),
        });
        if (t.IsSelfcheck) head.Children.Add(Chip("自检", "self"));
        head.Children.Add(Chip(t.StateLabel, StateKind(t.State)));
        DetailHost.Children.Add(head);
        DetailHost.Children.Add(Section("1", "网页端派了什么", AskBody(t)));
        DetailHost.Children.Add(Section("2", "Grok Build 在干什么", DoingBody(t)));
        DetailHost.Children.Add(Section("3", "交回了什么", ReturnBody(t)));
        Dispatcher.BeginInvoke(() => DetailScroll.ScrollToVerticalOffset(y));
    }

    UIElement AskBody(LiantiaoTask t)
    {
        string dir = string.IsNullOrWhiteSpace(t.Workdir) ? "—" : t.Workdir;
        if (!string.IsNullOrWhiteSpace(t.Worktree)) dir += "\nworktree: " + t.Worktree;
        if (!string.IsNullOrWhiteSpace(t.Branch)) dir += "\n分支 " + t.Branch;
        string who = PartyName(t.Dispatcher, t.DispatcherDisplay);
        string exe = PartyName(t.Executor, null);
        string own = "会话 " + t.SessionId + " · " + who + " → " + exe;
        return Kv(
            ("任务原文", Box(t.Prompt, false)),
            ("目录", Box(dir, true)),
            ("验收要求", WrapText(string.IsNullOrWhiteSpace(t.Acceptance) ? "—" : t.Acceptance)),
            ("归属", WrapText(own, tertiary: true)));
    }

    UIElement DoingBody(LiantiaoTask t)
    {
        var sp = new StackPanel();
        if (t.Progress.Count == 0)
        {
            sp.Children.Add(Muted("还没有进度", 4));
        }
        else
        {
            var tl = new StackPanel();
            for (int i = 0; i < t.Progress.Count; i++)
            {
                var p = t.Progress[i];
                bool last = i == t.Progress.Count - 1;
                string kind = !last ? "done" : t.State == "failed" ? "bad" : t.State is "running" or "queued" ? "now" : t.State == "interrupted" ? "bad" : "done";
                tl.Children.Add(TimelineRow(p, kind));
            }
            sp.Children.Add(new Border
            {
                BorderBrush = Res("SegmentTrack"), BorderThickness = new Thickness(2, 0, 0, 0),
                Padding = new Thickness(12, 0, 0, 0), Margin = new Thickness(4, 0, 0, 0), Child = tl,
            });
        }
        sp.Children.Add(new TextBlock { Text = "最近输出摘要", FontSize = 11.5, Foreground = Res("TextSecondary"), FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 10, 0, 0) });
        string tail = string.IsNullOrWhiteSpace(t.OutputTail) ? "还没有输出" : t.OutputTail.Trim();
        var log = new TextBox { Style = (Style)FindResource("LogBox"), Text = tail, MaxHeight = 140, BorderThickness = new Thickness(0) };
        sp.Children.Add(new Border
        {
            Background = Res("LogBg"), CornerRadius = new CornerRadius(8), Padding = new Thickness(8, 6, 8, 6),
            Margin = new Thickness(0, 6, 0, 0), Child = log,
        });
        return sp;
    }

    UIElement TimelineRow(LiantiaoProgress p, string kind)
    {
        var g = new Grid { Margin = new Thickness(0, 3, 0, 3) };
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        var dot = new Ellipse
        {
            Width = 8, Height = 8, VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(0, 0, 8, 0),
            Fill = kind switch
            {
                "done" => Res("Green"),
                "now" => Res("Accent"),
                "bad" => Res("Red"),
                _ => Res("Gray"),
            },
        };
        var time = Mono(p.T > 0 ? p.When.ToString("HH:mm:ss") : "—", 11);
        time.Foreground = Res("TextTertiary");
        time.Margin = new Thickness(0, 0, 8, 0);
        var msg = new TextBlock { Text = p.Text, FontSize = 12, TextWrapping = TextWrapping.Wrap, VerticalAlignment = VerticalAlignment.Center };
        Grid.SetColumn(time, 1);
        Grid.SetColumn(msg, 2);
        g.Children.Add(dot);
        g.Children.Add(time);
        g.Children.Add(msg);
        return g;
    }

    UIElement ReturnBody(LiantiaoTask t)
    {
        var sp = new StackPanel();
        if (t.IsSelfcheck)
            sp.Children.Add(Muted("自检任务，不计入汇总，不能当成正式结果取回。", 0));
        bool pending = string.IsNullOrWhiteSpace(t.Report) && t.State is "queued" or "running";
        if (pending)
        {
            sp.Children.Add(Muted(t.State == "queued" ? "尚未开始" : "执行中，完成后显示汇报", 8));
        }
        else
        {
            sp.Children.Add(Box(string.IsNullOrWhiteSpace(t.Report) ? "没有交回说明" : t.Report, false));
            if (t.ChangedFiles.Count > 0)
            {
                var files = new StackPanel { Margin = new Thickness(0, 8, 0, 0) };
                foreach (var f in t.ChangedFiles)
                {
                    var line = Mono(f, 11.5);
                    if (f.StartsWith("A ", StringComparison.Ordinal)) line.Foreground = Freeze("#1E8E3E");
                    else if (f.StartsWith("M ", StringComparison.Ordinal) || f.StartsWith("D ", StringComparison.Ordinal)) line.Foreground = Freeze("#A35A00");
                    files.Children.Add(line);
                }
                sp.Children.Add(files);
            }
        }
        var stats = new WrapPanel { Margin = new Thickness(0, 8, 0, 0) };
        stats.Children.Add(Chip("用时 " + DurationText(t.DurationSec), "q"));
        stats.Children.Add(Chip("花费 " + Money(t.CostUsd), "q"));
        string status = string.IsNullOrWhiteSpace(t.Status) ? "—" : t.Status.Trim();
        string sk = status.Equals("DONE", StringComparison.OrdinalIgnoreCase) || status.Equals("OK", StringComparison.OrdinalIgnoreCase) ? "ok"
            : status.Equals("FAILED", StringComparison.OrdinalIgnoreCase) || status.Equals("FAIL", StringComparison.OrdinalIgnoreCase) ? "fail" : "q";
        stats.Children.Add(Chip("STATUS=" + status, sk));
        sp.Children.Add(stats);
        return sp;
    }

    void PaintRejections()
    {
        RejHost.Children.Clear();
        RejHead.Children.Clear();
        RejHead.Children.Add(RejHeader());
        List<LiantiaoRejection> rows;
        try { rows = LiantiaoStore.Rejections(string.IsNullOrEmpty(_boardSession) ? null : _boardSession, 50); }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            RejCount.Text = "0";
            RejHost.Children.Add(Muted("拒收记录读取失败"));
            return;
        }
        RejCount.Text = rows.Count.ToString(CultureInfo.InvariantCulture);
        if (rows.Count == 0)
        {
            RejHost.Children.Add(Muted("还没有拒收记录"));
            return;
        }
        foreach (var r in rows) RejHost.Children.Add(RejRow(r));
    }

    UIElement RejHeader()
    {
        var g = RejGrid();
        AddCell(g, Header("时间"), 0);
        AddCell(g, Header("来源"), 1);
        AddCell(g, Header("动作"), 2);
        AddCell(g, Header("原因"), 3);
        return new Border { BorderBrush = Res("CardBorder"), BorderThickness = new Thickness(0, 0, 0, 1), Padding = new Thickness(4, 2, 4, 6), Child = g };
    }

    UIElement RejRow(LiantiaoRejection r)
    {
        var g = RejGrid();
        AddCell(g, Mono(r.Ts > 0 ? r.When.ToString("HH:mm:ss") : "—", 12), 0);
        AddCell(g, WrapText(string.IsNullOrWhiteSpace(r.Source) ? "—" : r.Source), 1);
        AddCell(g, WrapText(string.IsNullOrWhiteSpace(r.Action) ? "—" : r.Action), 2);
        var reason = new StackPanel();
        string text = LiantiaoStore.ReasonText(r.Reason);
        if (text.Length == 0) text = "—";
        var chip = Chip(text, "fail");
        chip.HorizontalAlignment = HorizontalAlignment.Left;
        reason.Children.Add(chip);
        if (!string.IsNullOrWhiteSpace(r.Detail) && r.Detail != r.Reason && r.Detail != text)
            reason.Children.Add(new TextBlock { Text = r.Detail, FontSize = 11.5, Foreground = Res("TextTertiary"), TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 3, 0, 0) });
        AddCell(g, reason, 3);
        return new Border
        {
            BorderBrush = Freeze("#F0F0F3"), BorderThickness = new Thickness(0, 0, 0, 1),
            Padding = new Thickness(4, 6, 4, 6), Child = g,
        };
    }

    static Grid RejGrid()
    {
        var g = new Grid();
        g.ColumnDefinitions.Add(Shared(72, "rjTime"));
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1.2, GridUnitType.Star), MinWidth = 60 });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star), MinWidth = 48 });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1.6, GridUnitType.Star), MinWidth = 72 });
        return g;
    }

    // ====================== 页头与状态 ======================

    void ReloadHead()
    {
        bool enabled = false;
        LiantiaoSession? cur = null;
        try
        {
            enabled = LiantiaoStore.Settings().Enabled;
            cur = LiantiaoStore.CurrentSession();
        }
        catch (Exception ex) { AppLog.Error("联调", ex); }
        string text;
        string kind;
        if (!enabled)
        {
            text = cur?.State == "checking" ? "○ 联调已关闭 · 自检将中断" : "○ 联调已关闭";
            kind = "q";
        }
        else if (cur?.State == "active") { text = "● 联调已开启 · " + cur.Id; kind = "on"; }
        else if (cur?.State == "awaiting_bind") { text = "● 待绑定协调码 · " + cur.Id; kind = "int"; }
        else if (cur?.State == "awaiting_confirm") { text = "● 待确认放行 · " + cur.Id; kind = "int"; }
        else if (cur?.State == "checking") { text = "● 联调自检中 · " + cur.Id; kind = "int"; }
        else if (cur?.State == "check_failed") { text = "○ 自检未通过 · " + cur.Id; kind = "fail"; }
        else { text = "○ 无进行中的会话"; kind = "q"; }
        var (bg, fg) = KindColors(kind);
        HeadState.Text = text;
        HeadState.Foreground = fg;
        HeadBorder.Background = bg;
    }

    // ====================== 小控件 ======================

    UIElement CheckRow(string mark, string name, bool? ok, string detail)
    {
        var g = new Grid();
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(28) });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        g.Children.Add(CheckBadge(ok));
        var text = new StackPanel { Margin = new Thickness(0, 0, 0, 2) };
        text.Children.Add(new TextBlock { Text = mark + " " + name, FontWeight = FontWeights.SemiBold, FontSize = 12.5 });
        text.Children.Add(new TextBlock
        {
            Text = detail, FontSize = 11.5, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 2, 0, 0),
            Foreground = ok == false ? Freeze("#C4170C") : Res("TextSecondary"),
        });
        Grid.SetColumn(text, 1);
        g.Children.Add(text);
        return new Border
        {
            BorderBrush = Freeze("#F0F0F3"), BorderThickness = new Thickness(0, 0, 0, 1),
            Padding = new Thickness(0, 8, 0, 8), Child = g,
        };
    }

    UIElement CheckBadge(bool? ok)
    {
        var badge = new Grid { Width = 18, Height = 18, VerticalAlignment = VerticalAlignment.Top, Margin = new Thickness(0, 1, 0, 0) };
        badge.Children.Add(new Ellipse { Fill = ok == true ? Res("Green") : ok == false ? Res("Red") : Res("Gray") });
        if (ok != null)
        {
            badge.Children.Add(new System.Windows.Shapes.Path
            {
                Data = (Geometry)FindResource(ok == true ? "Icon.Check" : "Icon.Close"),
                Stroke = Brushes.White, StrokeThickness = 1.6, Width = 10, Height = 10,
                Stretch = Stretch.Uniform, HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center,
                StrokeStartLineCap = PenLineCap.Round, StrokeEndLineCap = PenLineCap.Round, StrokeLineJoin = PenLineJoin.Round,
                Fill = Brushes.Transparent,
            });
        }
        return badge;
    }

    static string JoinReason(LiantiaoCheck c)
    {
        if (c.Reason.Length == 0) return c.Fix.Length == 0 ? "未通过" : "修复：" + c.Fix;
        if (c.Fix.Length == 0) return c.Reason;
        return c.Reason + " 修复：" + c.Fix;
    }

    static string CountLine(List<LiantiaoTask> tasks)
    {
        var real = tasks.Where(t => !t.IsSelfcheck).ToList();
        string Bit(string state, string label)
        {
            int n = real.Count(t => t.State == state);
            return n > 0 ? n.ToString(CultureInfo.InvariantCulture) + " " + label : "";
        }
        var bits = new[] { Bit("running", "执行中"), Bit("queued", "排队"), Bit("done", "完成"), Bit("failed", "失败"), Bit("interrupted", "中断") }
            .Where(s => s.Length > 0);
        string inner = string.Join(" · ", bits);
        string head = real.Count.ToString(CultureInfo.InvariantCulture) + " 个";
        return inner.Length == 0 ? head : head + "（" + inner + "）";
    }

    static string ConnLine(LiantiaoSession s)
    {
        string name = PartyName(s.Dispatcher, s.DispatcherDisplay);
        bool bound = !string.IsNullOrEmpty(s.DispatcherKey);
        if (string.IsNullOrWhiteSpace(s.ConnTag))
            return bound ? name + "（已绑定）" : name;
        return name + "（连接 " + s.ConnTag + (bound ? " · 已绑定" : "") + "）";
    }

    static string PartyName(string? key, string? display)
    {
        if (!string.IsNullOrWhiteSpace(display) && !string.Equals(display, key, StringComparison.Ordinal))
            return display!;
        return key switch
        {
            "grok_bot" => "Grok Bot",
            "grok_build" => "Grok Build",
            null or "" => "—",
            _ => key,
        };
    }

    static string ShortParty(string name) => name switch
    {
        "Grok Bot" => "Bot",
        "Grok Build" => "Build",
        _ => name,
    };

    static string StateKind(string state) => state switch
    {
        "running" => "run",
        "done" => "ok",
        "failed" => "fail",
        "interrupted" => "int",
        _ => "q",
    };

    (Brush Bg, Brush Fg) KindColors(string kind) => kind switch
    {
        "run" => (Freeze("#E6F0FF"), Freeze("#0060DF")),
        "ok" or "on" => (Freeze("#E7F7EC"), Freeze("#1E8E3E")),
        "fail" => (Res("DangerTintBg"), Freeze("#C4170C")),
        "int" => (Res("WarnTintBg"), Freeze("#A35A00")),
        "self" => (Freeze("#EDEDF0"), Freeze("#8E8E93")),
        _ => (Res("ChipBg"), Res("TextSecondary")),
    };

    Border Chip(string text, string kind)
    {
        var (bg, fg) = KindColors(kind);
        return new Border
        {
            Background = bg, CornerRadius = new CornerRadius(10), Padding = new Thickness(8, 2, 8, 2),
            Margin = new Thickness(0, 0, 6, 0), VerticalAlignment = VerticalAlignment.Center,
            Child = new TextBlock { Text = text, FontSize = 11, FontWeight = FontWeights.SemiBold, Foreground = fg },
        };
    }

    UIElement Section(string n, string title, UIElement body)
    {
        var sp = new StackPanel { Margin = new Thickness(0, 0, 0, 14) };
        var h = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 8) };
        h.Children.Add(new Border
        {
            Width = 18, Height = 18, CornerRadius = new CornerRadius(5), Background = Res("InfoTintBg"),
            Margin = new Thickness(0, 0, 6, 0),
            Child = new TextBlock
            {
                Text = n, FontSize = 11, FontWeight = FontWeights.SemiBold, Foreground = Res("Accent"),
                HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center,
            },
        });
        h.Children.Add(new TextBlock { Text = title, FontSize = 12.5, FontWeight = FontWeights.SemiBold, VerticalAlignment = VerticalAlignment.Center });
        sp.Children.Add(h);
        sp.Children.Add(body);
        return sp;
    }

    UIElement Kv(params (string K, UIElement V)[] rows)
    {
        var g = new Grid();
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(84) });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        for (int i = 0; i < rows.Length; i++)
        {
            g.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            var k = new TextBlock { Text = rows[i].K, Foreground = Res("TextSecondary"), FontSize = 12.5, Margin = new Thickness(0, 0, 8, 8) };
            Grid.SetRow(k, i);
            var v = rows[i].V;
            if (v is FrameworkElement fe) fe.Margin = new Thickness(0, 0, 0, 8);
            Grid.SetRow(v, i);
            Grid.SetColumn(v, 1);
            g.Children.Add(k);
            g.Children.Add(v);
        }
        return g;
    }

    UIElement Box(string text, bool mono) => new Border
    {
        Background = Res("FieldBg"), CornerRadius = new CornerRadius(7), Padding = new Thickness(8, 6, 8, 6),
        Child = new TextBlock
        {
            Text = string.IsNullOrWhiteSpace(text) ? "—" : text,
            TextWrapping = TextWrapping.Wrap, FontSize = mono ? 11.5 : 12,
            FontFamily = mono ? Mono() : (FontFamily)FindResource("UiFont"),
            LineHeight = mono ? 18 : 20,
        },
    };

    TextBlock WrapText(string text, bool tertiary = false) => new()
    {
        Text = text, FontSize = 12.5, TextWrapping = TextWrapping.Wrap,
        Foreground = tertiary ? Res("TextSecondary") : Res("TextPrimary"),
    };

    TextBlock Header(string text) => new()
    {
        Text = text, FontSize = 11.5, FontWeight = FontWeights.SemiBold, Foreground = Res("TextSecondary"),
    };

    TextBlock Muted(string text, double top = 12) => new()
    {
        Text = text, FontSize = 12.5, Foreground = Res("TextTertiary"),
        HorizontalAlignment = HorizontalAlignment.Center, Margin = new Thickness(0, top, 0, top),
        TextWrapping = TextWrapping.Wrap, TextAlignment = TextAlignment.Center,
    };

    TextBlock Mono(string text, double size) => new()
    {
        Text = text, FontFamily = Mono(), FontSize = size, VerticalAlignment = VerticalAlignment.Center,
    };

    FontFamily Mono() => (FontFamily)FindResource("MonoFont");

    Brush Res(string key) => (Brush)FindResource(key);

    static Brush Freeze(string hex)
    {
        var b = (SolidColorBrush)new BrushConverter().ConvertFromString(hex)!;
        b.Freeze();
        return b;
    }

    static string FormatMinutes(int minutes)
    {
        if (minutes >= 60 && minutes % 60 == 0) return (minutes / 60).ToString(CultureInfo.InvariantCulture) + " 小时";
        if (minutes > 60) return (minutes / 60).ToString(CultureInfo.InvariantCulture) + " 小时 " + (minutes % 60).ToString(CultureInfo.InvariantCulture) + " 分";
        return minutes.ToString(CultureInfo.InvariantCulture) + " 分钟";
    }

    static string Hms(TimeSpan t)
    {
        if (t < TimeSpan.Zero) t = TimeSpan.Zero;
        return ((int)t.TotalHours).ToString(CultureInfo.InvariantCulture) + ":" + t.Minutes.ToString("00") + ":" + t.Seconds.ToString("00");
    }

    static string DurationText(double? sec)
    {
        if (sec is not double s) return "—";
        if (s < 0) return "—";
        if (s > 0 && s < 1) return "1 秒内";
        int total = (int)Math.Round(s);
        if (total < 60) return total.ToString(CultureInfo.InvariantCulture) + " 秒";
        int m = total / 60, r = total % 60;
        if (m < 60) return r == 0 ? m + " 分" : m + " 分 " + r + " 秒";
        int h = m / 60;
        m %= 60;
        return m == 0 ? h + " 小时" : h + " 小时 " + m + " 分";
    }

    static string Money(double? v) =>
        v is double n ? "$" + n.ToString("0.00##", CultureInfo.InvariantCulture) : "—";

    sealed class PartyItem
    {
        public PartyItem(string key, string label) { Key = key; Label = label; }
        public string Key { get; }
        public string Label { get; }
        public override string ToString() => Label;
    }

    sealed class SessPick
    {
        public SessPick(string id, string label) { Id = id; Label = label; }
        public string Id { get; }
        public string Label { get; }
        public override string ToString() => Label;
    }
}
