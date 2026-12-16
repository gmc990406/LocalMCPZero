using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace ZERO.Services;

/// <summary>
/// 安装并登录本机 Tailscale。安装包随 ZERO 发布；登录用浏览器或一次性 auth key。
/// auth key 只写入临时文件交给 tailscale up，不进命令行，用完即删，不写入设置。
/// </summary>
public static class TailscaleSetup
{
    public static string? FindExe()
    {
        string[] roots =
        {
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
        };
        foreach (var root in roots)
        {
            if (string.IsNullOrEmpty(root)) continue;
            var path = Path.Combine(root, "Tailscale", "tailscale.exe");
            if (File.Exists(path)) return path;
        }
        return null;
    }

    public static string? FindBundledMsi()
    {
        string[] candidates =
        {
            Path.Combine(AppContext.BaseDirectory, TailscaleLaunch.MsiName),
            Path.Combine(AppContext.BaseDirectory, "Resources", TailscaleLaunch.MsiName),
        };
        foreach (var path in candidates)
            if (File.Exists(path)) return path;
        return null;
    }

    static string? TryExtractEmbeddedMsi()
    {
        using var stream = typeof(TailscaleSetup).Assembly.GetManifestResourceStream(TailscaleLaunch.MsiName);
        if (stream == null) return null;
        var dir = Path.Combine(Path.GetTempPath(), "ZERO-tailscale");
        Directory.CreateDirectory(dir);
        var target = Path.Combine(dir, TailscaleLaunch.MsiName);
        if (File.Exists(target))
        {
            try
            {
                if (new FileInfo(target).Length == stream.Length) return target;
            }
            catch { }
        }
        var temp = target + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            using (var fs = new FileStream(temp, FileMode.Create, FileAccess.Write, FileShare.None, 1024 * 1024))
                stream.CopyTo(fs);
            File.Move(temp, target, overwrite: true);
            return target;
        }
        catch
        {
            try { if (File.Exists(temp)) File.Delete(temp); } catch { }
            throw;
        }
    }

    public static async Task<string> EnsureInstalledAsync(Action<string> log, CancellationToken ct)
    {
        var existing = FindExe();
        if (existing != null) return existing;
        var msi = FindBundledMsi();
        bool extracted = false;
        if (msi == null)
        {
            log("正在释放内置的 Tailscale 安装包…");
            msi = await Task.Run(TryExtractEmbeddedMsi, ct);
            extracted = msi != null;
        }
        if (msi == null)
            throw new Exception("ZERO 内置与安装目录中均未找到 Tailscale 安装包，无法自动安装。");
        log("正在安装 Tailscale。Windows 会询问一次管理员权限，允许后不再弹出安装向导。");
        ct.ThrowIfCancellationRequested();
        int code;
        try
        {
            try { code = await RunElevatedAsync("msiexec.exe", $"/i \"{msi}\" /qn /norestart TS_NOLAUNCH=1 TS_UNATTENDEDMODE=always", ct); }
            catch (Win32Exception ex) when (ex.NativeErrorCode == 1223)
            {
                throw new Exception("安装 Tailscale 需要管理员权限。请在系统提示中选择允许。");
            }
        }
        finally
        {
            if (extracted)
            {
                try { File.Delete(msi); } catch { }
            }
        }
        if (code != 0 && code != 3010)
            throw new Exception(code == 1602 ? "Tailscale 安装已取消。" : $"Tailscale 安装失败，代码 {code}。");
        for (int i = 0; i < 40; i++)
        {
            ct.ThrowIfCancellationRequested();
            var exe = FindExe();
            if (exe != null)
            {
                log("Tailscale 已安装。");
                return exe;
            }
            await Task.Delay(500, ct);
        }
        throw new Exception("Tailscale 安装已结束，但没有找到 tailscale.exe。");
    }

    public static async Task<TailscaleLaunch.State> QueryAsync(string exe, CancellationToken ct)
    {
        var (code, stdout, _) = await RunAsync(exe, "status --json", ct, TimeSpan.FromSeconds(12));
        if (!TailscaleLaunch.TryParseStatus(stdout, out var state))
            throw new Exception(code == 0 ? "无法读取 Tailscale 状态。" : "Tailscale 没有响应。请确认 Tailscale 服务已启动。");
        return state;
    }

    public static async Task LoginWithBrowserAsync(string exe, Action<string> log, CancellationToken ct)
    {
        log("正在打开浏览器登录 Tailscale。");
        using var proc = Start(exe, "login", out var stdout, out var stderr);
        var opened = 0;
        void Consider(string? line)
        {
            if (line == null) return;
            var url = TailscaleLaunch.MatchLoginUrl(line);
            if (url == null || Interlocked.Exchange(ref opened, 1) != 0) return;
            log("已打开 Tailscale 登录页。");
            OpenBrowser(url);
        }
        var pumpOut = Task.Run(() =>
        {
            try { string? line; while ((line = stdout.ReadLine()) != null) Consider(line); }
            catch { }
        });
        var pumpErr = Task.Run(() =>
        {
            try { string? line; while ((line = stderr.ReadLine()) != null) Consider(line); }
            catch { }
        });
        try
        {
            for (int i = 0; i < 180; i++)
            {
                ct.ThrowIfCancellationRequested();
                TailscaleLaunch.State state;
                try { state = await QueryAsync(exe, ct); }
                catch (Exception) when (i < 5) { state = new TailscaleLaunch.State("", false, null, null); }
                if (Volatile.Read(ref opened) == 0 && state.AuthUrl != null && Interlocked.Exchange(ref opened, 1) == 0)
                {
                    log("已打开 Tailscale 登录页。");
                    OpenBrowser(state.AuthUrl);
                }
                if (state.LoggedIn)
                {
                    log("Tailscale 已登录" + (state.DnsName == null ? "。" : "：" + state.DnsName));
                    TryStop(proc);
                    return;
                }
                if (proc.HasExited && proc.ExitCode != 0 && i > 2)
                    throw new Exception("Tailscale 登录没有完成。");
                await Task.Delay(1000, ct);
            }
            throw new Exception("等待 Tailscale 登录超时。请在浏览器中完成登录后再启动。");
        }
        finally
        {
            TryStop(proc);
            try { await Task.WhenAll(pumpOut, pumpErr); } catch { }
        }
    }

    public static async Task LoginWithAuthKeyAsync(string exe, string key, Action<string> log, CancellationToken ct)
    {
        if (!TailscaleLaunch.IsAuthKey(key)) throw new Exception("Auth key 需要以 tskey-auth- 开头。");
        var path = Path.Combine(Path.GetTempPath(), "zero-tskey-" + Guid.NewGuid().ToString("N") + ".txt");
        log("正在使用 auth key 登录 Tailscale。");
        try
        {
            File.WriteAllText(path, key.Trim(), new UTF8Encoding(false));
            var (code, _, err) = await RunAsync(exe, "up --unattended --auth-key=file:" + path, ct, TimeSpan.FromSeconds(90));
            if (code != 0) throw new Exception(string.IsNullOrWhiteSpace(err) ? "Auth key 登录失败。" : "Auth key 登录失败。");
            var state = await QueryAsync(exe, ct);
            if (!state.LoggedIn) throw new Exception("Auth key 已提交，但 Tailscale 仍未登录。");
            log("Tailscale 已登录" + (state.DnsName == null ? "。" : "：" + state.DnsName));
        }
        finally
        {
            try { File.Delete(path); } catch { }
        }
    }

    public static void TryResetFunnel(string? exe)
    {
        if (string.IsNullOrEmpty(exe) || !File.Exists(exe)) return;
        try
        {
            using var proc = Process.Start(new ProcessStartInfo(exe, "funnel reset")
            {
                UseShellExecute = false,
                CreateNoWindow = true,
                WorkingDirectory = Path.GetDirectoryName(exe)!,
            });
            proc?.WaitForExit(4000);
        }
        catch { }
    }

    public static void OpenBrowser(string url)
    {
        Process.Start(new ProcessStartInfo(url) { UseShellExecute = true });
    }

    static Process Start(string exe, string args, out StreamReader stdout, out StreamReader stderr)
    {
        var proc = new Process
        {
            StartInfo = new ProcessStartInfo(exe, args)
            {
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
                WorkingDirectory = Path.GetDirectoryName(exe)!,
            },
            EnableRaisingEvents = true,
        };
        if (!proc.Start()) throw new Exception("无法启动 tailscale。");
        stdout = proc.StandardOutput;
        stderr = proc.StandardError;
        return proc;
    }

    static async Task<(int Code, string Stdout, string Stderr)> RunAsync(string exe, string args, CancellationToken ct, TimeSpan timeout)
    {
        using var proc = Start(exe, args, out var stdout, out var stderr);
        var outTask = stdout.ReadToEndAsync();
        var errTask = stderr.ReadToEndAsync();
        var delay = Task.Delay(timeout, ct);
        var finished = await Task.WhenAny(Task.Run(() => proc.WaitForExit(), ct), delay);
        if (finished == delay)
        {
            TryStop(proc);
            ct.ThrowIfCancellationRequested();
            throw new Exception("Tailscale 命令超时。");
        }
        ct.ThrowIfCancellationRequested();
        return (proc.ExitCode, await outTask, await errTask);
    }

    static Task<int> RunElevatedAsync(string file, string args, CancellationToken ct)
    {
        var proc = Process.Start(new ProcessStartInfo(file, args)
        {
            UseShellExecute = true,
            Verb = "runas",
            WindowStyle = ProcessWindowStyle.Hidden,
        }) ?? throw new Exception("无法启动 Tailscale 安装程序。");
        return Task.Run(() =>
        {
            while (!proc.WaitForExit(400)) ct.ThrowIfCancellationRequested();
            var code = proc.ExitCode;
            proc.Dispose();
            return code;
        }, ct);
    }

    static void TryStop(Process proc)
    {
        try { if (!proc.HasExited) proc.Kill(entireProcessTree: true); } catch { }
    }
}
