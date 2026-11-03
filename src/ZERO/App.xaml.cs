using System;
using System.Linq;
using System.Threading;
using System.Windows;

namespace ZERO;

public partial class App : Application
{
    static Mutex? _mutex;

    protected override void OnStartup(StartupEventArgs e)
    {
        // MCP 服务的界面自动化辅助进程：ZERO.exe --uia-helper（标准输入/输出逐行 JSON，不显示窗口、不占用单实例锁）
        if (Array.IndexOf(e.Args, "--uia-helper") >= 0)
        {
            ShutdownMode = ShutdownMode.OnExplicitShutdown;
            int code = 1;
            try { code = Services.UiaProvider.HelperMain(); }
            catch (Exception ex) { Services.AppLog.Error("界面自动化", ex); }
            Shutdown(code);
            return;
        }
        // 调试用：ZERO.exe --snapshot-dialog=目录  把各个对话框渲染为 PNG 后退出（不占用单实例锁）
        var dlgArg = Array.Find(e.Args, a => a.StartsWith("--snapshot-dialog="));
        if (dlgArg != null)
        {
            System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
            var dir = dlgArg["--snapshot-dialog=".Length..].Trim('"');
            ZeroDialog.RenderPreview(ZERO.MainWindow.TrustPrompt, System.IO.Path.Combine(dir, "dialog-trust.png"));
            ZeroDialog.RenderPreview(ZERO.MainWindow.RegenPrompt, System.IO.Path.Combine(dir, "dialog-regen.png"));
            ZeroDialog.RenderPreview(ZERO.MainWindow.ExitPrompt, System.IO.Path.Combine(dir, "dialog-exit.png"));
            ZeroDialog.RenderPreview(ZERO.MainWindow.StopFirstPrompt, System.IO.Path.Combine(dir, "dialog-info.png"));
            ZeroDialog.RenderPreview(new DialogSpec("ZERO 出错", "示例错误信息。", DialogKind.Error, "好", null), System.IO.Path.Combine(dir, "dialog-error.png"));
            Shutdown();
            return;
        }
        // 调试用：ZERO.exe --snapshot-history=路径.png  打开历史窗口并截图后退出（可用环境变量 ZERO_HISTORY_DB 指定测试数据库）
        var histArg = Array.Find(e.Args, a => a.StartsWith("--snapshot-history="));
        if (histArg != null)
        {
            System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
            var path = histArg["--snapshot-history=".Length..].Trim('"');
            var page = new HistoryWindow(Services.AppSettings.Load());
            var w = HostPageSnapshot(page);
            var t = new System.Windows.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(800) };
            int step = 0;
            t.Tick += (_, _) =>
            {
                if (step++ == 0) { page.SelectFirstForPreview(path.Contains("-tool") ? 0 : 2, path.Contains("-tool")); return; }
                t.Stop();
                page.SaveSnapshot(path);
                Shutdown();
            };
            t.Start();
            return;
        }
        // 调试用：ZERO.exe --snapshot-memory=路径.png（可用环境变量 ZERO_MEMORY_DB 指定测试数据库）
        var memArg = Array.Find(e.Args, a => a.StartsWith("--snapshot-memory="));
        if (memArg != null)
        {
            System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
            var path = memArg["--snapshot-memory=".Length..].Trim('"');
            var page = new MemoryWindow(Services.AppSettings.Load());
            var w = HostPageSnapshot(page);
            var t = new System.Windows.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(800) };
            int step = 0;
            t.Tick += (_, _) =>
            {
                if (step++ == 0) { page.SelectFirstForPreview(); return; }
                t.Stop();
                page.SaveSnapshot(path);
                Shutdown();
            };
            t.Start();
            return;
        }
        // 调试用：ZERO.exe --snapshot-permissions=路径.png（文件名含 -full 时显示全电脑访问模式）
        var permArg = Array.Find(e.Args, a => a.StartsWith("--snapshot-permissions="));
        if (permArg != null)
        {
            System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
            var path = permArg["--snapshot-permissions=".Length..].Trim('"');
            var page = new PermissionWindow(Services.AppSettings.Load(), null);
            page.SelectTab(path.Contains("-full"));
            var w = HostPageSnapshot(page);
            var t = new System.Windows.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(800) };
            t.Tick += (_, _) => { t.Stop(); page.SaveSnapshot(path); Shutdown(); };
            t.Start();
            return;
        }
        // 调试用：ZERO.exe --snapshot-governance=路径.png（文件名含 -review / -tasks / -audit / -policy 时显示对应页签；
        // 可用环境变量 ZERO_MEMORY_DB、ZERO_GOV_DB 指定测试数据库）
        var govArg = Array.Find(e.Args, a => a.StartsWith("--snapshot-governance="));
        if (govArg != null)
        {
            System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
            var path = govArg["--snapshot-governance=".Length..].Trim('"');
            var page = new GovernanceWindow(Services.AppSettings.Load());
            var w = HostPageSnapshot(page, 1200, 800);
            var tab = new[] { "review", "tasks", "audit", "policy" }.FirstOrDefault(k => path.Contains("-" + k)) ?? "overview";
            var t = new System.Windows.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(900) };
            int step = 0;
            t.Tick += (_, _) =>
            {
                if (step == 0) page.SelectTab(tab);
                else if (step == 1) page.SelectFirstForPreview();
                else { t.Stop(); page.SaveSnapshot(path); Shutdown(); }
                step++;
            };
            t.Start();
            return;
        }
        // 调试 / 测试用（都在单实例互斥之前处理，不影响正在运行的 ZERO；数据库可用 ZERO_GOV_DB 指向测试库）：
        //   ZERO.exe --snapshot-vision=路径.png [--select=标题关键字] [--width=1280 --height=800]
        //            [--vision-section=tasks|windows|log|grants|health] [--select-session=会话ID] [--vision-mode=restricted|full]
        //            [--dump-vision=状态.json] [--vision-stress=1]
        //            [--vision-scroll-probe=1]（测量定时刷新是否让列表跳动；结果写进 dump 的 scroll_probe）
        //            [--vision-list-mode=replace]（仅测量对比：退回旧的整表替换 ItemsSource）
        //   ZERO.exe --vision-ctl=pause|resume|cancel --sid=会话ID --rev=revision --out=结果.json
        //   ZERO.exe --selftest-vision-notifier=结果.json
        string? ArgOf(string k) => Array.Find(e.Args, a => a.StartsWith("--" + k + "="))?[(k.Length + 3)..].Trim('"');
        var ctlArg = ArgOf("vision-ctl");
        if (ctlArg != null)
        {
            var outPath = ArgOf("out");
            object result;
            try
            {
                long rev = long.TryParse(ArgOf("rev"), out var rv) ? rv : 0;
                var newRev = Services.VisualSessionStore.Control(ArgOf("sid") ?? "", ctlArg, rev);
                result = new { ok = true, action = ctlArg, revision = newRev };
            }
            catch (Services.VisualSessionStore.ControlException ex) { result = new { ok = false, code = ex.Code, message = ex.Message }; }
            catch (Exception ex) { result = new { ok = false, code = "INTERNAL", message = ex.GetType().Name + ": " + ex.Message }; }
            if (outPath != null) System.IO.File.WriteAllText(outPath, System.Text.Json.JsonSerializer.Serialize(result, JsonOut));
            Shutdown();
            return;
        }
        var maskArg = ArgOf("selftest-vision-mask");   // 复制诊断的网址打码 + 列表上限边界自检
        if (maskArg != null)
        {
            var urlCases = new (string input, string want)[]
            {
                ("打开 https://user:pw@mail.example.com:8443/inbox?id=42#msg 看看", "打开 https://mail.example.com 看看"),
                ("浏览器 · http://intranet.local/a/b/c…", "浏览器 · http://intranet.local"),
                ("目标 HTTPS://Example.org", "目标 https://Example.org"),
                ("file:///C:/Users/x/secret.txt", "file://…"),
                ("错误：导航到 https://shop.example.cn/cart?token=abc，页面没有响应", "错误：导航到 https://shop.example.cn，页面没有响应"),
                ("没有网址的文本", "没有网址的文本"),
                // 不带协议 / mailto / IPv6
                ("重置链接 www.x.com/reset?code=123456 已失效", "重置链接 www.x.com 已失效"),
                ("见 x.com/a?token=abc，然后重试", "见 x.com，然后重试"),
                ("打开 WWW.Example.ORG:9443/p#frag 看看", "打开 WWW.Example.ORG 看看"),
                ("内网 192.168.1.5:8080/admin?key=1 不通", "内网 192.168.1.5 不通"),
                ("联系 mailto:alice@example.com?subject=hi 处理", "联系 mailto:…@example.com 处理"),
                ("IPv6 http://[2001:db8::1]:9443/p?q=2 超时", "IPv6 http://[2001:db8::1] 超时"),
                ("本机 http://[fe80::1%eth0]/x 和 https://user:pw@[::1]:9000/y", "本机 http://[fe80::1%eth0] 和 https://[::1]"),
            };
            var cases = urlCases.Select(u => { var got = Services.VisualSessionStore.MaskUrls(u.input); return new { kind = "url", u.input, want = u.want, got, ok = got == u.want }; }).ToList<object>();
            // 不该打码的：普通中文、文件名、相对路径、版本号、邮箱（启发式见 VisualSessionStore.BareUrlRx）
            foreach (var keep in new[] { "已写入 report.md 和 docs/RESULT.md，日志见 C:\\tmp\\run.log", "备份到 notes.txt/old 目录", "版本 v1.2.3/构建 45.6 · 2026.10.28",
                                         "例如 e.g. 这样，邮箱 bob@example.com 不是网址", "src/ZERO/App.xaml.cs 第 152 行", "纯中文文本：已完成。下一步？" })
            {
                var got = Services.VisualSessionStore.MaskUrls(keep);
                cases.Add(new { kind = "url_keep", input = keep, want = keep, got, ok = got == keep });
            }
            foreach (var (inp, want) in new[] { ("浏览器 · https://user:pw@a.example.com:8443/x?q=1", "浏览器 · a.example.com"), ("浏览器 · http://intranet.local/a/b/c…", "浏览器 · intranet.local"),
                                                ("浏览器 · www.x.com/reset?code=9", "浏览器 · www.x.com"), ("浏览器 · http://[::1]:9000/y", "浏览器 · [::1]") })
            {
                var got = Services.VisualSessionStore.BrowserTargetText(inp);
                cases.Add(new { kind = "browser_target", input = inp, want, got, ok = got == want });
            }
            // 整段诊断：任务、错误、事件行里的网址都只剩协议+主机，浏览器目标只剩主机
            {
                var diag = Services.VisualSessionStore.DiagnosticsSelfTest();
                bool ok = !diag.Contains("token=", StringComparison.Ordinal) && !diag.Contains("/secret", StringComparison.Ordinal) && !diag.Contains("q=1", StringComparison.Ordinal)
                          && !diag.Contains("8443", StringComparison.Ordinal) && diag.Contains("目标：浏览器 · a.example.com", StringComparison.Ordinal);
                cases.Add(new { kind = "diagnostics", input = "Goal / LastError / 事件行", want = "无路径和参数", got = diag, ok });
            }
            foreach (var (lim, want) in new[] { (1, 50), (49, 50), (50, 50), (500, 500), (5000, 5000), (9999, 5000) })
            {
                var got = Services.VisualSessionStore.ClampListLimit(lim);
                cases.Add(new { kind = "list_limit", input = lim.ToString(), want = want.ToString(), got = got.ToString(), ok = got == want });
            }
            bool allOk = cases.All(x => (bool)x.GetType().GetProperty("ok")!.GetValue(x)!);
            System.IO.File.WriteAllText(maskArg, System.Text.Json.JsonSerializer.Serialize(new { ok = allOk, cases }, JsonOut));
            Shutdown();
            return;
        }
        var nsArg = ArgOf("selftest-vision-notifier");
        if (nsArg != null)
        {
            System.IO.File.WriteAllText(nsArg, System.Text.Json.JsonSerializer.Serialize(VisionNotifierSelfTest(), JsonOut));
            Shutdown();
            return;
        }
        var visArg = ArgOf("snapshot-vision");
        if (visArg != null)
        {
            System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
            _ = RunVisionSnapshot(visArg, ArgOf);
            return;
        }

        // 调试用：ZERO.exe --snapshot-main=路径.png [--page=...] [--width=] [--height=]
        // 可选：--gov-tab=overview|review|tasks|audit|policy  --audit-filter=trash|all|log
        //       --memory-tags=tag1,tag2  --memory-tag-popup=1
        //       --lt-tab=settings|session|board  --lt-task=任务编号
        // 不占服务端口。治理库用 ZERO_GOV_DB 指向隔离文件，避免写生产数据。
        var mainArg = Array.Find(e.Args, a => a.StartsWith("--snapshot-main="));
        if (mainArg != null)
        {
            System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
            var path = mainArg["--snapshot-main=".Length..].Trim('"');
            var page = Array.Find(e.Args, a => a.StartsWith("--page="))?["--page=".Length..].Trim('"') ?? "overview";
            var govTab = Array.Find(e.Args, a => a.StartsWith("--gov-tab="))?["--gov-tab=".Length..].Trim('"');
            var auditFilter = Array.Find(e.Args, a => a.StartsWith("--audit-filter="))?["--audit-filter=".Length..].Trim('"');
            var memTags = Array.Find(e.Args, a => a.StartsWith("--memory-tags="))?["--memory-tags=".Length..].Trim('"');
            bool memPopup = Array.Exists(e.Args, a => a == "--memory-tag-popup=1" || a == "--memory-tag-popup");
            var ltTab = Array.Find(e.Args, a => a.StartsWith("--lt-tab="))?["--lt-tab=".Length..].Trim('"');
            var ltTask = Array.Find(e.Args, a => a.StartsWith("--lt-task="))?["--lt-task=".Length..].Trim('"');
            var w = new MainWindow();
            w.WindowStartupLocation = WindowStartupLocation.Manual;
            w.Left = -4000; w.Top = 0; w.ShowActivated = false; w.ShowInTaskbar = false;
            NeverActivate(w);   // 实测仅 ShowActivated=false 时主窗口快照仍会短暂成为前台窗口；加 WS_EX_NOACTIVATE 彻底不抢焦点
            var widthArg = Array.Find(e.Args, a => a.StartsWith("--width="));
            var heightArg = Array.Find(e.Args, a => a.StartsWith("--height="));
            if (widthArg != null && double.TryParse(widthArg["--width=".Length..], out var ww)) w.Width = ww;
            if (heightArg != null && double.TryParse(heightArg["--height=".Length..], out var hh)) w.Height = hh;
            w.Show();
            w.ApplySizeTierPublic();
            var t = new System.Windows.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(700) };
            int step = 0;
            int storageWait = 0;
            t.Tick += (_, _) =>
            {
                if (step == 0) { w.Navigate(page); step++; return; }
                if (step == 1)
                {
                    w.ApplySnapshotExtras(govTab, auditFilter, memTags, memPopup, ltTab, ltTask);
                    step++;
                    return;
                }
                if (page == "data" && w.IsDataLoading && storageWait++ < 85) return;
                t.Stop(); w.SaveSnapshot(path); Shutdown();
            };
            t.Start();
            return;
        }
        _mutex = new Mutex(true, "ZERO_SingleInstance_8f3a", out bool isNew);
        if (!isNew)
        {
            ZeroDialog.Show(null, new DialogSpec("ZERO 已在运行", "请在系统托盘中找到它。", DialogKind.Info, "好", null));
            Shutdown();
            return;
        }
        Services.AppLog.SessionHeader();
        AppDomain.CurrentDomain.UnhandledException += (_, args) => Services.AppLog.Write("崩溃", args.ExceptionObject?.ToString() ?? "");
        DispatcherUnhandledException += (_, args) =>
        {
            Services.AppLog.Error("界面", args.Exception);
            ZeroDialog.Show(Current.MainWindow, new DialogSpec("ZERO 出错", args.Exception.Message, DialogKind.Error, "好", null));
            args.Handled = true;
        };
        if (Array.Exists(e.Args, a => a.StartsWith("--snapshot=")))
            System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
        base.OnStartup(e);
        // Render a real, responsive first-run splash *before* reading/migrating settings
        // and opening databases. No blocking disk work is performed on this frame.
        var splashBody = new System.Windows.Controls.StackPanel { Margin = new Thickness(26) };
        splashBody.Children.Add(new System.Windows.Controls.TextBlock
        {
            Text = "ZERO · 正在启动", FontSize = 20, FontWeight = FontWeights.SemiBold,
            Foreground = System.Windows.Media.Brushes.Black
        });
        splashBody.Children.Add(new System.Windows.Controls.TextBlock
        {
            Text = "正在校验统一数据目录、加载配置和恢复运行环境…",
            FontSize = 12.5, Foreground = System.Windows.Media.Brushes.DimGray,
            TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 14, 0, 17)
        });
        splashBody.Children.Add(new System.Windows.Controls.ProgressBar
        {
            IsIndeterminate = true, Height = 6, BorderThickness = new Thickness(0),
            Foreground = new System.Windows.Media.SolidColorBrush(System.Windows.Media.Color.FromRgb(58, 131, 224))
        });
        var splash = new Window
        {
            Title = "ZERO · 正在启动", Width = 410, Height = 172, ResizeMode = ResizeMode.NoResize,
            WindowStyle = WindowStyle.None, AllowsTransparency = true,
            Background = System.Windows.Media.Brushes.White, Content = splashBody,
            WindowStartupLocation = WindowStartupLocation.CenterScreen, ShowInTaskbar = false
        };
        splash.Show();
        // A previous startup migrated large databases on the UI thread, appearing frozen.
        Dispatcher.BeginInvoke(new Action(async () =>
        {
            try
            {
                var settings = await System.Threading.Tasks.Task.Run(Services.AppSettings.Load);
                var window = new MainWindow(settings);
                MainWindow = window;
                window.Show();
                splash.Close();
            }
            catch (Exception ex)
            {
                Services.AppLog.Error("启动", ex);
                splash.Close();
                ZeroDialog.Show(null, new DialogSpec("启动失败", ex.Message, DialogKind.Error, "好", null));
                Shutdown(1);
            }
        }), System.Windows.Threading.DispatcherPriority.Background);
    }

    static readonly System.Text.Json.JsonSerializerOptions JsonOut = new()
    {
        WriteIndented = true,
        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
    };

    /// <summary>
    /// 视觉工作台离屏快照：按窗口宽度套用与主窗口相同的尺寸档（&lt;1280 小 / &lt;1500 中 / 其余大），
    /// 页面宽度 = 窗口宽 − 侧栏 − 左右内边距 − 24（阴影与外边距）。窗口在屏幕外、不激活、不进任务栏，不抢焦点。
    /// </summary>
    async System.Threading.Tasks.Task RunVisionSnapshot(string path, Func<string, string?> arg)
    {
        double W = double.TryParse(arg("width"), out var ww) ? ww : 0, H = double.TryParse(arg("height"), out var hh) ? hh : 0;
        string tier = "size-l"; double side = 240, padX = 28, padY = 22, listCol = 340, visionList = 300, shotMin = 440, gap = 18;
        if (W > 0 && W < 1280) { tier = "size-s"; side = 200; padX = 18; padY = 16; listCol = 260; visionList = 240; shotMin = 280; gap = 14; }
        else if (W > 0 && W < 1500) { tier = "size-m"; side = 220; padX = 24; padY = 20; listCol = 300; visionList = 280; shotMin = 360; gap = 16; }
        double pw = W > 0 ? W - side - 2 * padX - 24 : 1200, ph = H > 0 ? H - 2 * padY - 64 : 800;
        VisualTasksPanel.LegacyReplaceList = arg("vision-list-mode") == "replace";
        var page = new VisionWindow(Services.AppSettings.Load(), null);
        var mode = arg("vision-mode");
        if (mode is "full" or "restricted") page.ModeOverride = mode;
        var w = HostPageSnapshot(page, pw, ph);
        if (W > 0) page.ApplySizeTier(tier, listCol, visionList, shotMin, gap);
        var tasks = page.TasksPanel;
        var sw = System.Diagnostics.Stopwatch.StartNew();
        while (tasks.RefreshCount < 1 && sw.ElapsedMilliseconds < 15000) await System.Threading.Tasks.Task.Delay(100);

        double maxGap = 0; int switches = 0;
        if (arg("vision-stress") == "1")
        {
            // 测量界面线程最长停顿：50ms 定时器两次触发的间隔减去 50ms
            var gapWatch = System.Diagnostics.Stopwatch.StartNew(); long lastTick = 0;
            var probe = new System.Windows.Threading.DispatcherTimer(System.Windows.Threading.DispatcherPriority.Normal) { Interval = TimeSpan.FromMilliseconds(50) };
            probe.Tick += (_, _) => { long now = gapWatch.ElapsedMilliseconds; if (lastTick > 0) maxGap = Math.Max(maxGap, now - lastTick - 50); lastTick = now; };
            probe.Start();
            var sel = arg("select");
            var order = new[] { "windows", "log", "grants", "health", "tasks" };
            for (int i = 0; i < 4; i++)
                foreach (var sec in order)
                {
                    if (sec == "windows") page.SelectFirstForPreview(sel ?? "__zvfix_no_match__");   // 只会选中测试夹具窗口
                    else page.ShowSection(sec);
                    switches++;
                    _ = tasks.RefreshAsync();
                    await System.Threading.Tasks.Task.Delay(250);
                }
            probe.Stop();
        }
        page.ShowSection(arg("vision-section") ?? "tasks");
        var sid = arg("select-session");
        if (!string.IsNullOrEmpty(sid)) page.SelectVisualSession(sid);
        await tasks.RefreshAsync();
        await System.Threading.Tasks.Task.Delay(1500);   // 详情（事件、缩略图）异步加载
        object? scrollProbe = arg("vision-scroll-probe") == "1" ? await tasks.ScrollProbeAsync() : null;
        var dump = arg("dump-vision");
        if (dump != null)
        {
            var o = System.Text.Json.JsonSerializer.SerializeToNode(tasks.DumpState(), JsonOut)!.AsObject();
            if (scrollProbe != null) o["scroll_probe"] = System.Text.Json.JsonSerializer.SerializeToNode(scrollProbe, JsonOut);
            o["tier"] = tier; o["page_width"] = pw; o["page_height"] = ph;
            o["stress_switches"] = switches; o["max_dispatcher_gap_ms"] = maxGap;
            System.IO.File.WriteAllText(dump, o.ToJsonString(JsonOut));
        }
        page.SaveSnapshot(path);
        Shutdown();
    }

    /// <summary>托盘通知去重的进程内自测（纯逻辑，不弹任何气泡）</summary>
    static object VisionNotifierSelfTest()
    {
        var n = new Services.VisionNotifier();
        var t0 = new DateTime(2026, 1, 1, 10, 0, 0);
        var res = new System.Collections.Generic.List<object>();
        bool all = true;
        void Check(string name, bool ok, object detail) { all &= ok; res.Add(new { name, ok, detail }); }
        static Services.VisionNotifier.Proc P(int pid, string name, DateTime st) => new(pid, name, st);
        var a = P(100, "notepad", t0); var b = P(200, "calc", t0.AddMinutes(1));
        var r = n.UpdateProcesses(new[] { a }, t0);
        Check("首轮只建立基线", r.Count == 0, r.Select(x => x.Name));
        r = n.UpdateProcesses(new[] { a, b }, t0.AddMinutes(1));
        Check("新进程提醒一次", r.Count == 1 && r[0].Name == "calc", r.Select(x => x.Name));
        r = n.UpdateProcesses(new[] { a, b }, t0.AddMinutes(2));
        Check("同一进程不重复提醒", r.Count == 0, r.Select(x => x.Name));
        r = n.UpdateProcesses(new[] { a }, t0.AddMinutes(3));
        Check("进程退出后从已知集合移除", r.Count == 0 && n.KnownCount == 1, new { known = n.KnownCount });
        var b2 = P(200, "calc", t0.AddMinutes(4));
        r = n.UpdateProcesses(new[] { a, b2 }, t0.AddMinutes(4));
        Check("PID 退出后再出现：识别为新进程，但同名 10 分钟内不重复弹", r.Count == 0 && n.KnownCount == 2, new { notified = r.Select(x => x.Name), known = n.KnownCount });
        r = n.UpdateProcesses(new[] { a }, t0.AddMinutes(20));
        var b3 = P(200, "calc", t0.AddMinutes(21));
        r = n.UpdateProcesses(new[] { a, b3 }, t0.AddMinutes(21));
        Check("去重窗口过后再出现会再次提醒", r.Count == 1 && r[0].Name == "calc", r.Select(x => x.Name));
        var reuse = P(100, "mspaint", t0.AddMinutes(22));
        r = n.UpdateProcesses(new[] { reuse, b3 }, t0.AddMinutes(22));
        Check("PID 被其他进程复用：按新进程提醒", r.Count == 1 && r[0].Name == "mspaint", r.Select(x => x.Name));
        r = n.UpdateProcesses(new[] { reuse, b3, P(300, "chrome", t0.AddMinutes(23)), P(301, "chrome", t0.AddMinutes(23)), P(302, "Code", t0.AddMinutes(23)) }, t0.AddMinutes(23));
        var pn = Services.VisionNotifier.ProcessNotice(r, false);
        Check("同轮多个新进程合并为一条、同名只算一次", r.Count == 2 && pn != null, new { notified = r.Select(x => x.Name), text = pn?.Text });

        var s = new Services.VisionNotifier();
        var x0 = s.UpdateSessions(new[] { ("s1", "会话 1", "running", "导出图层"), ("s9", "会话 9", "waiting_user", "旧任务") });
        Check("会话首轮只建立基线（已有的等待不补弹）", x0 == null, x0);
        var x1 = s.UpdateSessions(new[] { ("s1", "会话 1", "waiting_user", "导出图层"), ("s9", "会话 9", "waiting_user", "旧任务") });
        Check("进入等待用户时提醒，并记住会话 ID", x1?.SessionId == "s1" && x1.Kind == "session", x1);
        var x2 = s.UpdateSessions(new[] { ("s1", "会话 1", "waiting_user", "导出图层") });
        Check("状态不变不重复提醒", x2 == null, x2);
        var x3 = s.UpdateSessions(new[] { ("s1", "会话 1", "waiting_user", "导出图层"), ("s2", "会话 2", "failed", "B"), ("s3", "会话 3", "suspected_disconnected", "C") });
        Check("多个会话同时需要关注时合并为一条，点击定位到第一条", x3?.SessionId == "s2" && x3.Text.Contains("另有 1 个"), x3);
        s.UpdateSessions(new[] { ("s1", "会话 1", "running", "导出图层") });
        var x4 = s.UpdateSessions(new[] { ("s1", "会话 1", "waiting_user", "导出图层") });
        Check("恢复后再次进入等待会再次提醒", x4?.SessionId == "s1", x4);
        var x5 = s.UpdateSessions(new[] { ("s1", "会话 1", "completed", "导出图层") });
        Check("正常完成不弹通知", x5 == null, x5);
        return new { ok = all, cases = res };
    }

    static Window HostPageSnapshot(System.Windows.Controls.UserControl page, double width = 1100, double height = 720)
    {
        var w = new Window
        {
            Content = page,
            Width = width,
            Height = height,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Left = -4000,
            Top = 0,
            ShowActivated = false,
            WindowStyle = WindowStyle.None,
            AllowsTransparency = false,
            Background = System.Windows.Media.Brushes.White,
            ShowInTaskbar = false,
        };
        NeverActivate(w);
        w.Show();
        return w;
    }

    [System.Runtime.InteropServices.DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW")] static extern IntPtr GetWindowLongPtr(IntPtr h, int i);
    [System.Runtime.InteropServices.DllImport("user32.dll", EntryPoint = "SetWindowLongPtrW")] static extern IntPtr SetWindowLongPtr(IntPtr h, int i, IntPtr v);

    /// <summary>快照 / 调试窗口：窗口句柄创建时加 WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW，系统不会把它设为前台窗口，也不进 Alt+Tab</summary>
    static void NeverActivate(Window w)
    {
        w.SourceInitialized += (_, _) =>
        {
            const int GWL_EXSTYLE = -20; const long WS_EX_NOACTIVATE = 0x08000000, WS_EX_TOOLWINDOW = 0x80;
            var h = new System.Windows.Interop.WindowInteropHelper(w).Handle;
            SetWindowLongPtr(h, GWL_EXSTYLE, new IntPtr(GetWindowLongPtr(h, GWL_EXSTYLE).ToInt64() | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW));
        };
    }
}
