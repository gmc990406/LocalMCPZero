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
    string? _passSession;
    DateTime? _passExp;
    double _passTotalSec = 1;
    string? _boardSession;
    string? _taskId;
    string? _preferTask;
    readonly List<RemainBind> _remains = new();
    readonly Dictionary<string, string> _partyByKey = new(StringComparer.Ordinal);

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
        BoardScroll.SizeChanged += (_, _) => FitBoard();
        Loaded += (_, _) => { _timer.Start(); Reload(); };
        Action onHeal = () => Dispatcher.Invoke(PaintGrokMcp);
        GrokMcpConnectionManager.Changed += onHeal;
        Unloaded += (_, _) =>
        {
            _timer.Stop();
            ClearPasscode();
            GrokMcpConnectionManager.Changed -= onHeal;
        };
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
        BdRow1.Height = stack ? GridLength.Auto : GridLength.Auto;
        BdRow2.Height = stack ? GridLength.Auto : new GridLength(0);
        BdRow3.Height = stack ? GridLength.Auto : new GridLength(0);
        BdTasks.Margin = new Thickness(0, 0, 0, gap);
        BdRightGap.Height = new GridLength(gap);
        RecordScroll.MaxHeight = stack ? 240 : double.PositiveInfinity;
        if (stack)
        {
            BdColL.Width = new GridLength(1, GridUnitType.Star);
            BdGap.Width = new GridLength(0);
            BdColR.Width = new GridLength(0);
            BdRight.Visibility = Visibility.Collapsed;
            Adopt(BoardGrid, BdTasks);
            Adopt(BoardGrid, BdDetail);
            Adopt(BoardGrid, BdRej);
            Adopt(BoardGrid, BdRecord);
            Put(BdTasks, 0, 0, 1, 1);
            Put(BdDetail, 1, 0, 1, 1);
            Put(BdRej, 2, 0, 1, 1);
            Put(BdRecord, 3, 0, 1, 1);
            BdDetail.Margin = new Thickness(0, 0, 0, gap);
            BdRej.Margin = new Thickness(0, 0, 0, gap);
            BdRecord.Margin = new Thickness(0);
        }
        else
        {
            BdColL.Width = new GridLength(1.3, GridUnitType.Star);
            BdGap.Width = new GridLength(gap);
            BdColR.Width = new GridLength(1, GridUnitType.Star);
            BdRight.Visibility = Visibility.Visible;
            Adopt(BoardGrid, BdTasks);
            Adopt(BoardGrid, BdRej);
            Adopt(BoardGrid, BdRight);
            Adopt(BdRight, BdDetail);
            Adopt(BdRight, BdRecord);
            Put(BdTasks, 0, 0, 1, 1);
            Put(BdRej, 1, 0, 1, 1);
            Put(BdRight, 0, 2, 2, 1);
            Put(BdDetail, 0, 0, 1, 1);
            Put(BdRecord, 2, 0, 1, 1);
            BdDetail.Margin = new Thickness(0);
            BdRej.Margin = new Thickness(0);
            BdRecord.Margin = new Thickness(0);
            BdRight.Margin = new Thickness(0);
        }
    }

    static void Adopt(Panel parent, FrameworkElement child)
    {
        if (ReferenceEquals(child.Parent, parent)) return;
        if (child.Parent is Panel old) old.Children.Remove(child);
        parent.Children.Add(child);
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
            _parallel = s.MaxParallel;
            _sessionMinutes = s.SessionMinutes;
            _workroot = StoragePaths.Category("work");
            ParValue.Text = _parallel + " 个";
            DurValue.Text = FormatMinutes(_sessionMinutes);
            ShowRoot();
            SyncStepButtons();
            PassNote.Text = "每点一次都新建一个会话，并生成只属于这个会话的协调码。新码不会顶掉其他会话，也不会换掉已有会话的码。把码告诉网页端 AI 才能绑定，用一次即作废。协调码 "
                + s.PasscodeMinutes.ToString(CultureInfo.InvariantCulture)
                + " 分钟内有效，过期或离开本页后不再显示。";
            PaintRegisteredParties();
            PaintProxies();
            PaintHook();
            PaintGrokMcp();
            string cm = GovernanceStore.Get("liantiao.context_default").Trim().ToUpperInvariant();
            if (cm is not ("AUTO" or "NEW" or "RESUME" or "FORK")) cm = "AUTO";
            foreach (var item in ContextDefault.Items.OfType<ComboBoxItem>())
            {
                if (string.Equals(item.Tag as string, cm, StringComparison.Ordinal))
                {
                    ContextDefault.SelectedItem = item;
                    break;
                }
            }
            ContextWatch.IsChecked = GovernanceStore.Get("liantiao.context_watch") != "0";
            int n = GovernanceStore.GetInt("liantiao.context_token_warning");
            ContextTokenThreshold.Text = (n >= 50000 && n <= 1000000 ? n : 250000).ToString(CultureInfo.InvariantCulture);
        }
        finally { _loading = false; }
        PaintPass();
    }

    void ContextDefault_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_loading || ContextDefault.SelectedItem is not ComboBoxItem item) return;
        string mode = item.Tag as string ?? "AUTO";
        if (mode is not ("AUTO" or "NEW" or "RESUME" or "FORK")) return;
        try { GovernanceStore.Set("liantiao.context_default", mode); }
        catch (Exception ex) { AppLog.Error("联调上下文", ex); Hint("保存上下文模式失败。"); }
    }

    void ContextWatch_Changed(object sender, RoutedEventArgs e)
    {
        if (_loading) return;
        try { GovernanceStore.Set("liantiao.context_watch", ContextWatch.IsChecked == true ? "1" : "0"); }
        catch (Exception ex) { AppLog.Error("联调上下文", ex); Hint("保存上下文预警失败。"); }
    }

    void ContextTokenThreshold_LostFocus(object sender, RoutedEventArgs e)
    {
        if (_loading) return;
        if (!int.TryParse(ContextTokenThreshold.Text, NumberStyles.Integer, CultureInfo.InvariantCulture, out int n)
            || n < 50000 || n > 1000000)
        {
            Hint("Token 预警阈值必须在 50000–1000000 之间。");
            return;
        }
        try { GovernanceStore.Set("liantiao.context_token_warning", n.ToString(CultureInfo.InvariantCulture)); }
        catch (Exception ex) { AppLog.Error("联调上下文", ex); Hint("保存 Token 预警值失败。"); }
    }

    void PaintGrokMcp()
    {
        string state = string.IsNullOrWhiteSpace(GrokMcpConnectionManager.StateText)
            ? "未检查" : GrokMcpConnectionManager.StateText.Trim();
        string detail = GrokMcpConnectionManager.DetailText ?? "";
        GrokMcpState.Text = string.IsNullOrWhiteSpace(detail)
            ? "Grok zero MCP：" + state
            : "Grok zero MCP：" + state + "。" + detail;
    }

    void PaintHook()
    {
        var (url, secretSet) = LiantiaoStore.Webhook();
        HookUrl.Text = url;
        HookSecret.Password = "";
        HookState.Text = secretSet
            ? "已保存签名密钥。地址框留空并保存会清掉地址；密钥框留空则保留原密钥。"
            : "尚未配置签名密钥。密钥框留空表示不改已保存的密钥。";
    }

    void SaveHook_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            if (!LiantiaoStore.SaveWebhook(HookUrl.Text, HookSecret.Password, true, out string error))
            {
                Hint(string.IsNullOrWhiteSpace(error) ? "通知设置没有写入。" : error);
                return;
            }
            HookSecret.Password = "";
            PaintHook();
            Hint("完成通知已保存。");
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("通知设置没有写入。");
        }
    }

    void ClearHook_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            LiantiaoStore.ClearWebhook();
            HookUrl.Text = "";
            HookSecret.Password = "";
            PaintHook();
            Hint("完成通知已清除。");
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("通知设置没有清除。");
        }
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
                "关闭后所有联调工具一律拒绝调用，全部进行中的会话立即中断。",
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

    void PaintRegisteredParties()
    {
        PartyHost.Children.Clear();
        List<LiantiaoParty> rows;
        try { rows = LiantiaoStore.RecentParties(40); }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            PartyEmpty.Text = "参与方读取失败";
            PartyEmpty.Visibility = Visibility.Visible;
            return;
        }
        var stateBySession = new Dictionary<string, string>(StringComparer.Ordinal);
        try
        {
            foreach (var s in LiantiaoStore.Sessions(200))
                stateBySession[s.Id] = s.State;
        }
        catch (Exception ex) { AppLog.Error("联调", ex); }
        var visible = rows.Where(p => !PartyArchived(p, stateBySession)).ToList();
        PartyEmpty.Text = "还没有登记参与方。网页端绑定协调码后会出现在这里。";
        PartyEmpty.Visibility = visible.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        foreach (var p in visible) PartyHost.Children.Add(RegisteredPartyRow(p));
    }

    /// <summary>已拒绝，或会话已关闭、过期、紧急停止。查不到会话时不当作结束，避免一次读失败把还在用的参与方藏掉。</summary>
    static bool PartyArchived(LiantiaoParty p, Dictionary<string, string> stateBySession)
    {
        if (p.Decision == "rejected") return true;
        return stateBySession.TryGetValue(p.SessionId, out var state) && state is "closed" or "expired" or "stopped";
    }

    UIElement RegisteredPartyRow(LiantiaoParty p)
    {
        var g = new Grid { Margin = new Thickness(0, 6, 0, 6) };
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        var id = Mono(p.SessionId, 12);
        id.Margin = new Thickness(0, 0, 10, 0);
        var body = new WrapPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
        body.Children.Add(new TextBlock
        {
            Text = PartyTitle(p),
            FontSize = 12.5,
            VerticalAlignment = VerticalAlignment.Center,
            Margin = new Thickness(0, 0, 8, 0),
            TextWrapping = TextWrapping.Wrap,
        });
        body.Children.Add(Chip(ProbeLabel(p.Probe), ProbeKind(p.Probe)));
        string? decided = DecisionLine(p);
        if (decided != null)
        {
            body.Children.Add(new TextBlock
            {
                Text = decided,
                FontSize = 12,
                Foreground = Res("TextSecondary"),
                VerticalAlignment = VerticalAlignment.Center,
                Margin = new Thickness(2, 0, 0, 0),
            });
        }
        Grid.SetColumn(body, 1);
        g.Children.Add(id);
        g.Children.Add(body);
        return new Border
        {
            BorderBrush = Freeze("#F0F0F3"),
            BorderThickness = new Thickness(0, 0, 0, 1),
            Padding = new Thickness(0, 2, 0, 2),
            Child = g,
        };
    }

    void PaintProxies()
    {
        ProxyHost.Children.Clear();
        List<LiantiaoExecutorProxy> rows;
        try { rows = LiantiaoStore.ExecutorProxies(); }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            ProxyHost.Children.Add(Muted("执行方代理读取失败", 4));
            return;
        }
        if (rows.All(e => !string.Equals(e.Name, "grok_build", StringComparison.Ordinal)))
            rows.Insert(0, new LiantiaoExecutorProxy("grok_build", "system", ""));
        rows.Sort((a, b) =>
        {
            int rank(LiantiaoExecutorProxy e) => e.Name == "grok_build" ? 0 : 1;
            int c = rank(a).CompareTo(rank(b));
            return c != 0 ? c : string.Compare(a.Name, b.Name, StringComparison.Ordinal);
        });
        foreach (var ex in rows) ProxyHost.Children.Add(ProxyBlock(ex));
    }

    UIElement ProxyBlock(LiantiaoExecutorProxy ex)
    {
        var sp = new StackPanel { Margin = new Thickness(0, 0, 0, 12) };
        sp.Children.Add(new TextBlock
        {
            Text = PartyName(ex.Name, null),
            FontWeight = FontWeights.SemiBold,
            FontSize = 13,
            Margin = new Thickness(0, 0, 0, 6),
        });
        string group = "px-" + ex.Name;
        var url = new TextBox
        {
            Text = ex.Url,
            MinHeight = 32,
            FontSize = 12.5,
            FontFamily = Mono(),
            VerticalContentAlignment = VerticalAlignment.Center,
            Padding = new Thickness(8, 4, 8, 4),
            IsEnabled = ex.Mode == "custom",
            ToolTip = "自定义代理地址",
            Margin = new Thickness(0, 6, 0, 0),
        };
        void Choose(string mode)
        {
            url.IsEnabled = mode == "custom";
            if (_loading) return;
            try
            {
                LiantiaoStore.SetExecutorProxy(ex.Name, mode, url.Text.Trim());
                AppLog.Write("联调", "已更新执行方 " + ex.Name + " 的代理模式");
                Hint("");
            }
            catch (Exception exn)
            {
                AppLog.Error("联调", exn);
                Hint("代理设置没有写入。");
            }
        }
        var modes = new (string Mode, string Label)[]
        {
            ("system", "跟随系统"),
            ("off", "不用代理"),
            ("custom", "自定义"),
        };
        var radios = new WrapPanel { Orientation = Orientation.Horizontal };
        foreach (var (mode, label) in modes)
        {
            var rb = new RadioButton
            {
                Content = label,
                GroupName = group,
                IsChecked = ex.Mode == mode,
                Margin = new Thickness(0, 0, 16, 4),
                VerticalAlignment = VerticalAlignment.Center,
                FontSize = 12.5,
            };
            string picked = mode;
            rb.Checked += (_, _) => Choose(picked);
            radios.Children.Add(rb);
        }
        url.LostFocus += (_, _) =>
        {
            if (_loading || url.IsEnabled != true) return;
            Choose("custom");
        };
        sp.Children.Add(radios);
        sp.Children.Add(url);
        sp.Children.Add(new TextBlock
        {
            Text = "自定义时填写地址。跟随系统会自动使用本机的代理设置。",
            FontSize = 11.5,
            Foreground = Res("TextTertiary"),
            TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 4, 0, 0),
        });
        return sp;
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
        WorkRoot.ToolTip = "固定工作目录 · 所有任务产物统一归档在 ZERO-Data 下";
        ClearRootBtn.IsEnabled = false;
    }

    void SetWorkroot(string path)
    {
        _workroot = StoragePaths.Category("work"); // Fixed under ZERO-Data; external paths are never authorized.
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
            // 明文只留在本页字段里。切走、隐藏或过期后丢掉，不写日志。每次点击都是新会话。
            var got = await Task.Run(LiantiaoStore.BeginCoordination);
            if (!IsLoaded || _tab != "settings" || !IsVisible) return;
            _pass = got.code;
            _passSession = got.sessionId;
            _passExp = got.expires;
            _passTotalSec = Math.Max(1, (got.expires - DateTime.Now).TotalSeconds);
            PaintPass();
            AppLog.Write("联调", "已为新会话生成协调码 " + got.sessionId);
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
        _passSession = null;
        _passExp = null;
        if (Digit0 != null) PaintPass();
    }

    void PaintPass()
    {
        bool show = _pass is { Length: 6 } && _passExp is DateTime exp && exp > DateTime.Now;
        if (!show) { _pass = null; _passSession = null; _passExp = null; }
        if (PassFor != null)
        {
            PassFor.Text = show && !string.IsNullOrEmpty(_passSession)
                ? "本码只属于新会话 " + _passSession + "。再点一次会另开一个会话，界面只保留这一张码。"
                : "";
        }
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
            Hint("协调码已过期，请重新新建。");
            return;
        }
        PassLeft.Text = $"{(int)left.TotalMinutes:00}:{left.Seconds:00}";
        double track = CodeTrack.ActualWidth;
        CodeBar.Width = track <= 0 ? 0 : Math.Max(0, track * left.TotalSeconds / _passTotalSec);
    }

    // ====================== 会话 ======================

    void ReloadSession()
    {
        double y = PanelSession.VerticalOffset;
        PaintSessionCards();
        PaintStop();
        PanelSession.ScrollToVerticalOffset(y);
    }

    void PaintSessionCards()
    {
        _remains.Clear();
        SessionHost.Children.Clear();
        List<LiantiaoSession> rows;
        try { rows = LiantiaoStore.Sessions(40); }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            SessionEmpty.Visibility = Visibility.Visible;
            SessionEmpty.Text = "会话读取失败";
            return;
        }
        rows = rows.OrderByDescending(IsLive).ThenByDescending(s => s.OpenedAt).ToList();
        SessionEmpty.Text = "还没有联调会话";
        SessionEmpty.Visibility = rows.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        foreach (var s in rows)
        {
            List<LiantiaoTask> tasks;
            List<LiantiaoParty> parties;
            try
            {
                tasks = LiantiaoStore.Tasks(s.Id);
                parties = LiantiaoStore.Parties(s.Id);
            }
            catch (Exception ex)
            {
                AppLog.Error("联调", ex);
                continue;
            }
            SessionHost.Children.Add(SessionCard(s, tasks, parties));
        }
    }

    UIElement SessionCard(LiantiaoSession s, List<LiantiaoTask> tasks, List<LiantiaoParty> parties)
    {
        bool live = IsLive(s);
        var (status, kind) = SessionStatus(s);
        var head = new DockPanel { Margin = new Thickness(0, 0, 0, 8) };
        var chip = Chip(status, kind);
        chip.HorizontalAlignment = HorizontalAlignment.Right;
        DockPanel.SetDock(chip, Dock.Right);
        var id = Mono(s.Id, 20);
        id.FontWeight = FontWeights.SemiBold;
        head.Children.Add(chip);
        head.Children.Add(id);

        var body = new StackPanel();
        body.Children.Add(head);
        body.Children.Add(PartyBlock(s, tasks, parties));

        var countLabel = new TextBlock { FontSize = 12.5, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 8, 0, 0) };
        countLabel.Inlines.Add(new Run("任务 ") { Foreground = Res("TextSecondary") });
        countLabel.Inlines.Add(new Run(CountLine(tasks)));
        body.Children.Add(countLabel);

        var remainRow = new TextBlock { FontSize = 12.5, Margin = new Thickness(0, 6, 0, 0), TextWrapping = TextWrapping.Wrap };
        remainRow.Inlines.Add(new Run("剩余时长 ") { Foreground = Res("TextSecondary") });
        var leftRun = new Run("—") { FontFamily = Mono() };
        var totalRun = new Run("") { FontFamily = Mono() };
        remainRow.Inlines.Add(leftRun);
        remainRow.Inlines.Add(totalRun);
        body.Children.Add(remainRow);
        if (live && s.ExpiresAt > 0)
        {
            var track = new Grid { Height = 6, Margin = new Thickness(0, 8, 0, 0) };
            track.Children.Add(new Border { Background = Res("SegmentTrack"), CornerRadius = new CornerRadius(3) });
            var bar = new Border
            {
                HorizontalAlignment = HorizontalAlignment.Left,
                Width = 0,
                Background = Res("Accent"),
                CornerRadius = new CornerRadius(3),
            };
            track.Children.Add(bar);
            body.Children.Add(track);
            var bind = new RemainBind(s, leftRun, totalRun, bar, track);
            _remains.Add(bind);
            track.SizeChanged += (_, _) => PaintRemain(bind);
            PaintRemain(bind);
        }
        else
        {
            leftRun.Text = s.ClosedLocal is DateTime closed ? "已结束 " + closed.ToString("MM-dd HH:mm") : "—";
        }

        if (parties.Any(NeedsDecision))
        {
            body.Children.Add(new TextBlock
            {
                Text = "需要你自己去取结果，或者让 AI 来查",
                FontSize = 12.5,
                Foreground = Freeze("#8A5300"),
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 10, 0, 0),
            });
        }

        var actions = new WrapPanel { Margin = new Thickness(0, 12, 0, 0) };
        foreach (var p in parties.Where(NeedsDecision))
        {
            actions.Children.Add(DecisionButton(s.Id, p.DispatcherKey, true, PartyTitle(p)));
            actions.Children.Add(DecisionButton(s.Id, p.DispatcherKey, false, PartyTitle(p)));
        }
        var close = new Button
        {
            Style = (Style)FindResource("PrimaryButton"),
            Background = Res("Red"),
            Content = "关闭会话",
            Margin = new Thickness(0, 0, 8, 8),
            IsEnabled = live,
            Tag = s.Id,
        };
        close.Click += Close_Click;
        actions.Children.Add(close);
        if (live)
        {
            var extend = new Button
            {
                Style = (Style)FindResource("SecondaryButton"),
                Content = "延长 30 分钟",
                Margin = new Thickness(0, 0, 8, 8),
                Tag = s.Id,
            };
            extend.Click += Extend_Click;
            actions.Children.Add(extend);
        }
        body.Children.Add(actions);

        var card = new Border
        {
            Style = (Style)FindResource("Card"),
            Margin = new Thickness(0, 0, 0, 12),
            Cursor = Cursors.Hand,
            Child = body,
        };
        if (s.Id == _boardSession) card.BorderBrush = Res("Accent");
        card.MouseLeftButtonUp += (_, e) =>
        {
            if (e.OriginalSource is DependencyObject src && InsideButton(src)) return;
            OpenBoard(s.Id);
        };
        return card;
    }

    UIElement PartyBlock(LiantiaoSession s, List<LiantiaoTask> tasks, List<LiantiaoParty> parties)
    {
        var sp = new StackPanel();
        if (parties.Count == 0)
        {
            string from = PartyName(s.Dispatcher, s.DispatcherDisplay);
            string to = string.IsNullOrWhiteSpace(s.Executor) ? "尚未派活" : PartyName(s.Executor, null);
            sp.Children.Add(PairLine(from + " → " + to, null, null));
            return sp;
        }
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var p in parties)
        {
            if (p.DispatcherKey.Length > 0) seen.Add(p.DispatcherKey);
            var exes = tasks
                .Where(t => t.DispatcherKey == p.DispatcherKey && !string.IsNullOrWhiteSpace(t.Executor))
                .Select(t => t.Executor)
                .Distinct(StringComparer.Ordinal)
                .ToList();
            string who = PartyTitle(p);
            if (exes.Count == 0) sp.Children.Add(PairLine(who + " → 尚未派活", p.Probe, DecisionLine(p)));
            else foreach (var ex in exes) sp.Children.Add(PairLine(who + " → " + PartyName(ex, null), p.Probe, DecisionLine(p)));
        }
        foreach (var t in tasks)
        {
            if (t.DispatcherKey.Length == 0 || !seen.Add(t.DispatcherKey)) continue;
            string who = PartyName(t.Dispatcher, t.DispatcherDisplay);
            string to = string.IsNullOrWhiteSpace(t.Executor) ? "尚未派活" : PartyName(t.Executor, null);
            sp.Children.Add(PairLine(who + " → " + to, null, null));
        }
        return sp;
    }

    UIElement PairLine(string text, string? probe, string? decision)
    {
        var wrap = new WrapPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 2, 0, 2) };
        wrap.Children.Add(new TextBlock
        {
            Text = text,
            FontSize = 12.5,
            VerticalAlignment = VerticalAlignment.Center,
            Margin = new Thickness(0, 0, 8, 0),
            TextWrapping = TextWrapping.Wrap,
        });
        if (!string.IsNullOrEmpty(probe)) wrap.Children.Add(Chip(ProbeLabel(probe), ProbeKind(probe)));
        if (!string.IsNullOrEmpty(decision))
        {
            wrap.Children.Add(new TextBlock
            {
                Text = decision,
                FontSize = 12,
                Foreground = Res("TextSecondary"),
                VerticalAlignment = VerticalAlignment.Center,
            });
        }
        return wrap;
    }

    Button DecisionButton(string sessionId, string key, bool accept, string who)
    {
        var b = new Button
        {
            Style = (Style)FindResource(accept ? "PrimaryButton" : "SecondaryButton"),
            Content = (accept ? "确认放行" : "拒绝") + " · " + who,
            Margin = new Thickness(0, 0, 8, 8),
            Tag = new DecisionTag(sessionId, key, accept),
        };
        b.Click += Decision_Click;
        return b;
    }

    void TickRemain()
    {
        foreach (var b in _remains) PaintRemain(b);
    }

    void PaintRemain(RemainBind b)
    {
        var total = b.Session.ExpiresLocal - b.Session.OpenedLocal;
        if (total < TimeSpan.Zero) total = TimeSpan.Zero;
        var left = b.Session.ExpiresLocal - DateTime.Now;
        if (left < TimeSpan.Zero) left = TimeSpan.Zero;
        b.Left.Text = Hms(left);
        b.Total.Text = " / " + Hms(total);
        double span = total.TotalSeconds;
        double frac = span <= 0 ? 0 : 1 - left.TotalSeconds / span;
        double w = b.Track.ActualWidth;
        b.Bar.Width = w <= 0 ? 0 : Math.Max(0, w * Math.Clamp(frac, 0, 1));
    }

    void OpenBoard(string id)
    {
        if (string.IsNullOrWhiteSpace(id)) return;
        _boardSession = id;
        _taskId = null;
        _preferTask = null;
        if (_tab == "board") ReloadBoard();
        else SelectTab("board");
    }

    void Decision_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button b || b.Tag is not DecisionTag tag) return;
        try
        {
            bool ok = LiantiaoStore.RequestPartyDecision(tag.SessionId, tag.Key, tag.Accept);
            AppLog.Write("联调", ok
                ? (tag.Accept ? "已请求确认放行 " + tag.SessionId : "已请求拒绝放行 " + tag.SessionId)
                : "放行决定未写入 " + tag.SessionId);
            Hint(ok
                ? (tag.Accept ? "已请求确认放行。巡检会执行并写入审计。" : "已请求拒绝。巡检会执行并写入审计。")
                : "这个参与方现在不能确认。");
            ReloadSession();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("放行决定没有写入。");
        }
    }

    void Close_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button b || b.Tag is not string id || id.Length == 0) return;
        if (!ZeroDialog.Show(Window.GetWindow(this), new DialogSpec(
            "关闭会话？",
            "关闭会话 " + id + "？未完成的任务将标记为「中断」。",
            DialogKind.Danger, "关闭会话", "取消"))) return;
        try
        {
            bool ok = LiantiaoStore.CloseSession(id, "手动关闭");
            AppLog.Write("联调", ok ? "已请求关闭会话 " + id : "关闭会话未写入 " + id);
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
        if (sender is not Button b || b.Tag is not string id || id.Length == 0) return;
        try
        {
            bool ok = LiantiaoStore.RequestExtend(id, 30);
            AppLog.Write("联调", ok ? "已请求延长会话 " + id : "延长会话未写入 " + id);
            Hint(ok ? "已请求延长 30 分钟，总时长不超过 12 小时。" : "这个会话现在不能延长。");
            ReloadSession();
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            Hint("延长会话失败。");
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
        if (!string.IsNullOrEmpty(_preferTask))
        {
            try
            {
                var hinted = LiantiaoStore.Task(_preferTask);
                if (hinted != null && hinted.SessionId.Length > 0) _boardSession = hinted.SessionId;
            }
            catch (Exception ex) { AppLog.Error("联调", ex); }
        }
        List<LiantiaoSession> sessions;
        try { sessions = LiantiaoStore.Sessions(40); }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            ShowBoard(false);
            PaintRecord();
            return;
        }
        _loading = true;
        try
        {
            var items = sessions.Select(s => new SessPick(s.Id, s.Id + " · " + s.StateLabel)).ToList();
            SessionPick.ItemsSource = items;
            var pick = string.IsNullOrEmpty(_boardSession) ? null : items.FirstOrDefault(i => i.Id == _boardSession);
            SessionPick.SelectedItem = pick;
            _boardSession = pick?.Id;
        }
        finally { _loading = false; }
        PaintRecord();
        if (string.IsNullOrEmpty(_boardSession))
        {
            ShowBoard(false);
            _taskId = null;
            return;
        }
        ShowBoard(true);
        PaintTasks();
        PaintRejections();
    }

    void ShowBoard(bool on)
    {
        BoardEmpty.Visibility = Visibility.Collapsed;
        BoardScroll.Visibility = Visibility.Visible;
        if (on) return;
        TaskCaption.Text = "任务";
        TaskHead.Children.Clear();
        TaskHost.Children.Clear();
        TaskHost.Children.Add(Muted("请先在会话中选择一个会话"));
        RejHost.Children.Clear();
        RejCount.Text = "0";
        ShowDetail(null);
    }

    void PaintRecord()
    {
        RecordHost.Children.Clear();
        List<LiantiaoSession> sessions;
        List<LiantiaoParty> parties;
        try
        {
            sessions = LiantiaoStore.Sessions(80);
            parties = LiantiaoStore.RecentParties(80);
        }
        catch (Exception ex)
        {
            AppLog.Error("联调", ex);
            RecordCount.Text = "0";
            RecordEmpty.Text = "联调记录读取失败";
            RecordEmpty.Visibility = Visibility.Visible;
            return;
        }
        var byId = new Dictionary<string, LiantiaoSession>(StringComparer.Ordinal);
        foreach (var s in sessions) byId[s.Id] = s;
        var partiesBySession = new Dictionary<string, List<LiantiaoParty>>(StringComparer.Ordinal);
        foreach (var p in parties)
        {
            if (!partiesBySession.TryGetValue(p.SessionId, out var list))
            {
                list = new List<LiantiaoParty>();
                partiesBySession[p.SessionId] = list;
            }
            list.Add(p);
        }
        var seen = new HashSet<string>(StringComparer.Ordinal);
        var lines = new List<(string Id, string Name, string? State, bool Rejected)>();
        foreach (var s in sessions)
        {
            if (!IsTerminal(s)) continue;
            seen.Add(s.Id);
            partiesBySession.TryGetValue(s.Id, out var ps);
            ps ??= new List<LiantiaoParty>();
            lines.Add((s.Id, RecordName(s, ps), s.State, ps.Any(p => p.Decision == "rejected")));
        }
        foreach (var p in parties)
        {
            if (p.Decision != "rejected" || seen.Contains(p.SessionId)) continue;
            if (byId.TryGetValue(p.SessionId, out var s) && IsTerminal(s)) continue;
            lines.Add((p.SessionId, PartyTitle(p), null, true));
        }
        RecordCount.Text = lines.Count.ToString(CultureInfo.InvariantCulture);
        RecordEmpty.Text = "还没有已拒绝或已结束的会话。";
        RecordEmpty.Visibility = lines.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        foreach (var line in lines)
            RecordHost.Children.Add(RecordRow(line.Id, line.Name, line.State, line.Rejected));
    }

    static bool IsTerminal(LiantiaoSession s) => s.State is "closed" or "expired" or "stopped";

    static string RecordName(LiantiaoSession s, List<LiantiaoParty> parties)
    {
        var names = parties.Select(PartyTitle).Where(n => n.Length > 0 && n != "未命名派单方").Distinct().ToList();
        if (names.Count > 0) return string.Join("、", names);
        string pretty = PartyName(s.Dispatcher, s.DispatcherDisplay);
        if (pretty.Length > 0 && pretty != "—"
            && !string.Equals(pretty, s.DispatcherKey, StringComparison.Ordinal)
            && !string.Equals(pretty, s.Dispatcher, StringComparison.Ordinal))
            return pretty;
        return "—";
    }

    UIElement RecordRow(string sessionId, string name, string? state, bool rejected)
    {
        var g = new Grid { Margin = new Thickness(0, 6, 0, 6) };
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        var id = Mono(sessionId, 12);
        id.Margin = new Thickness(0, 0, 10, 0);
        var body = new WrapPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
        body.Children.Add(new TextBlock
        {
            Text = name,
            FontSize = 12.5,
            VerticalAlignment = VerticalAlignment.Center,
            Margin = new Thickness(0, 0, 8, 0),
            TextWrapping = TextWrapping.Wrap,
        });
        if (!string.IsNullOrEmpty(state))
        {
            var (text, kind) = TerminalLabel(state);
            body.Children.Add(Chip(text, kind));
        }
        if (rejected) body.Children.Add(Chip("已拒绝", "fail"));
        Grid.SetColumn(body, 1);
        g.Children.Add(id);
        g.Children.Add(body);
        return new Border
        {
            BorderBrush = Freeze("#F0F0F3"),
            BorderThickness = new Thickness(0, 0, 0, 1),
            Padding = new Thickness(0, 2, 0, 2),
            Child = g,
        };
    }

    static (string Text, string Kind) TerminalLabel(string state) => state switch
    {
        "closed" => ("已关闭", "q"),
        "expired" => ("已过期", "int"),
        "stopped" => ("已紧急停止", "fail"),
        _ => (LiantiaoStore.StateText(state), "q"),
    };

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
            ShowBoard(false);
            _taskId = null;
            return;
        }
        LoadPartyNames(_boardSession);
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
            string from = FlowFrom(t);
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
        head.Children.Add(Chip("执行 " + t.StateLabel, StateKind(t.State)));
        head.Children.Add(Chip("投递 " + LiantiaoStore.EventDelivery(t.Id), "q"));
        head.Children.Add(Chip("验收 " + AcceptWord(t.AcceptanceStatus), AcceptKind(t.AcceptanceStatus)));
        DetailHost.Children.Add(head);
        string plan = LiantiaoStore.PlanCaption(t.SessionId);
        if (plan.Length > 0) DetailHost.Children.Add(Muted(plan));
        var fail = FailCallout(t);
        if (fail != null) DetailHost.Children.Add(fail);
        DetailHost.Children.Add(Section("1", "网页端派了什么", AskBody(t)));
        DetailHost.Children.Add(Section("2", "Grok Build 在干什么", DoingBody(t)));
        DetailHost.Children.Add(Section("3", "交回了什么", ReturnBody(t)));
        Dispatcher.BeginInvoke(() => DetailScroll.ScrollToVerticalOffset(y));
    }

    static string AcceptWord(string? status)
    {
        string accept = string.IsNullOrWhiteSpace(status) ? "PENDING" : status.Trim();
        return accept switch
        {
            "PASSED" => "通过",
            "REJECTED" => "未通过",
            "NEEDS_APPROVAL" => "待批准",
            _ => "待验收",
        };
    }

    static string AcceptKind(string? status)
    {
        string accept = string.IsNullOrWhiteSpace(status) ? "PENDING" : status.Trim();
        if (accept == "PASSED") return "ok";
        if (accept == "REJECTED") return "fail";
        return "q";
    }

    UIElement AskBody(LiantiaoTask t)
    {
        string dir = string.IsNullOrWhiteSpace(t.Workdir) ? "—" : t.Workdir;
        if (!string.IsNullOrWhiteSpace(t.Worktree)) dir += "\nworktree: " + t.Worktree;
        if (!string.IsNullOrWhiteSpace(t.Branch)) dir += "\n分支 " + t.Branch;
        string who = FlowFrom(t);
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
        if (!t.IsSelfcheck)
        {
            string accept = string.IsNullOrWhiteSpace(t.AcceptanceStatus) ? "PENDING" : t.AcceptanceStatus.Trim();
            string ak = accept == "PASSED" ? "ok" : accept == "REJECTED" ? "fail" : "q";
            string al = accept switch
            {
                "PASSED" => "验收通过",
                "REJECTED" => "验收未通过",
                "NEEDS_APPROVAL" => "待批准",
                _ => "待验收",
            };
            stats.Children.Add(Chip(al, ak));
        }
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
        List<LiantiaoSession> lives = new();
        try
        {
            enabled = LiantiaoStore.Settings().Enabled;
            lives = LiantiaoStore.LiveSessions();
        }
        catch (Exception ex) { AppLog.Error("联调", ex); }
        var cur = lives.Count == 0 ? null : lives[0];
        string text;
        string kind;
        if (!enabled)
        {
            text = lives.Any(s => s.State == "checking") ? "○ 联调已关闭 · 自检将中断" : "○ 联调已关闭";
            kind = "q";
        }
        else if (lives.Count > 1)
        {
            text = "● " + lives.Count.ToString(CultureInfo.InvariantCulture) + " 个进行中的会话";
            kind = lives.Any(s => s.State == "active") ? "on" : "int";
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

    static string CountLine(List<LiantiaoTask> tasks)
    {
        var real = tasks.Where(t => !t.IsSelfcheck).ToList();
        string Bit(string state, string label) =>
            real.Count(t => t.State == state).ToString(CultureInfo.InvariantCulture) + " " + label;
        string inner = string.Join(" · ", new[]
        {
            Bit("queued", "排队"), Bit("running", "执行中"), Bit("done", "完成"),
            Bit("failed", "失败"), Bit("blocked", "阻塞"), Bit("interrupted", "中断"),
        });
        return real.Count.ToString(CultureInfo.InvariantCulture) + " 个 · " + inner;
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

    static string PartyTitle(LiantiaoParty p)
    {
        if (!string.IsNullOrWhiteSpace(p.DispatcherDisplay)) return p.DispatcherDisplay;
        if (!string.IsNullOrWhiteSpace(p.DispatcherName)) return p.DispatcherName;
        return "未命名派单方";
    }

    static string ProbeLabel(string? probe) => probe switch
    {
        "push" => "可推送",
        "manual" => "需手动取",
        "pending" => "探测中",
        _ => "探测中",
    };

    static string ProbeKind(string? probe) => probe switch
    {
        "push" => "ok",
        "manual" => "int",
        "pending" => "run",
        _ => "q",
    };

    static string? DecisionLine(LiantiaoParty p)
    {
        if (p.Decision == "confirmed") return "已确认放行";
        if (p.Decision == "rejected") return "已拒绝";
        if (p.Probe == "manual" && p.Released) return "已确认放行";
        if (p.ConfirmRequested) return "已请求放行，等待巡检";
        if (p.RejectRequested) return "已请求拒绝，等待巡检";
        return null;
    }

    static bool NeedsDecision(LiantiaoParty p) =>
        p.Probe == "manual" && !p.Released && p.Decision.Length == 0 && !p.ConfirmRequested && !p.RejectRequested;

    static (string Text, string Kind) SessionStatus(LiantiaoSession s) => s.State switch
    {
        "active" or "checking" => ("进行中", "on"),
        "awaiting_bind" => ("待绑定", "run"),
        "awaiting_confirm" => ("待确认", "int"),
        "check_failed" => ("自检未通过", "fail"),
        "closed" => ("已关闭", "q"),
        "expired" => ("已过期", "int"),
        "stopped" => ("已紧急停止", "fail"),
        _ => (s.StateLabel.Length == 0 ? "未知" : s.StateLabel, "q"),
    };

    static bool IsLive(LiantiaoSession s) =>
        s.State is "awaiting_bind" or "awaiting_confirm" or "checking" or "active" or "check_failed";

    static bool InsideButton(DependencyObject src)
    {
        for (DependencyObject? d = src; d != null; d = VisualTreeHelper.GetParent(d))
            if (d is Button) return true;
        return false;
    }

    void LoadPartyNames(string sessionId)
    {
        _partyByKey.Clear();
        try
        {
            foreach (var p in LiantiaoStore.Parties(sessionId))
                if (p.DispatcherKey.Length > 0) _partyByKey[p.DispatcherKey] = PartyTitle(p);
        }
        catch (Exception ex) { AppLog.Error("联调", ex); }
    }

    string FlowFrom(LiantiaoTask t)
    {
        if (t.DispatcherKey.Length > 0 && _partyByKey.TryGetValue(t.DispatcherKey, out var name) && name.Length > 0)
            return name;
        return PartyName(t.Dispatcher, t.DispatcherDisplay);
    }

    UIElement? FailCallout(LiantiaoTask t)
    {
        bool hasReason = !string.IsNullOrWhiteSpace(t.FailReason);
        bool hasFix = !string.IsNullOrWhiteSpace(t.FailFix);
        if (!hasReason && !hasFix) return null;
        var sp = new StackPanel();
        if (hasReason)
        {
            sp.Children.Add(new TextBlock { Text = "失败原因", FontSize = 11.5, FontWeight = FontWeights.SemiBold, Foreground = Freeze("#9B1C14") });
            sp.Children.Add(new TextBlock
            {
                Text = t.FailReason.Trim(),
                FontSize = 12.5,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 2, 0, 0),
                Foreground = Freeze("#9B1C14"),
            });
        }
        if (hasFix)
        {
            sp.Children.Add(new TextBlock
            {
                Text = "修复建议",
                FontSize = 11.5,
                FontWeight = FontWeights.SemiBold,
                Foreground = Freeze("#9B1C14"),
                Margin = new Thickness(0, hasReason ? 8 : 0, 0, 0),
            });
            sp.Children.Add(new TextBlock
            {
                Text = t.FailFix.Trim(),
                FontSize = 12.5,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 2, 0, 0),
                Foreground = Freeze("#9B1C14"),
            });
        }
        return new Border
        {
            Background = Res("DangerTintBg"),
            CornerRadius = new CornerRadius(8),
            Padding = new Thickness(10, 8, 10, 8),
            Margin = new Thickness(0, 0, 0, 12),
            Child = sp,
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
        "blocked" => "fail",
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

    sealed class RemainBind
    {
        public RemainBind(LiantiaoSession session, Run left, Run total, Border bar, FrameworkElement track)
        {
            Session = session;
            Left = left;
            Total = total;
            Bar = bar;
            Track = track;
        }
        public LiantiaoSession Session { get; }
        public Run Left { get; }
        public Run Total { get; }
        public Border Bar { get; }
        public FrameworkElement Track { get; }
    }

    sealed class DecisionTag
    {
        public DecisionTag(string sessionId, string key, bool accept)
        {
            SessionId = sessionId;
            Key = key;
            Accept = accept;
        }
        public string SessionId { get; }
        public string Key { get; }
        public bool Accept { get; }
    }

    sealed class SessPick
    {
        public SessPick(string id, string label) { Id = id; Label = label; }
        public string Id { get; }
        public string Label { get; }
        public override string ToString() => Label;
    }
}
