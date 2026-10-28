using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using ZERO.Services;

// T014：自愈（退避、单飞、上限放弃、探针触发恢复、MCP ping 探针）。
// 端口与 Token 通过环境变量传入（ZVFIX_PORT / ZVFIX_TOKEN），Token 不输出。
static class Program
{
    static readonly List<object> Results = new();
    static bool _allOk = true;

    static void Check(string name, bool ok, object? detail = null)
    {
        _allOk &= ok;
        Results.Add(new { name, ok, detail });
    }

    // 模拟“服务进程”：启动后 aliveMs 毫秒自行退出（退出码 code），不需要强杀
    static Process StartChild(int aliveMs, int code)
    {
        var psi = new ProcessStartInfo("powershell.exe", $"-NoProfile -NonInteractive -Command \"Start-Sleep -Milliseconds {aliveMs}; exit {code}\"")
        { CreateNoWindow = true, UseShellExecute = false, WindowStyle = ProcessWindowStyle.Hidden };
        return Process.Start(psi)!;
    }

    static async Task Main()
    {
        var fast = new SupervisorOptions { MaxRestarts = 3, Window = TimeSpan.FromMinutes(1), BaseDelay = TimeSpan.FromMilliseconds(200),
                                           MaxDelay = TimeSpan.FromMilliseconds(700), ProbeInterval = TimeSpan.FromMilliseconds(200),
                                           ProbeTimeout = TimeSpan.FromSeconds(2), ProbeFailures = 3 };
        // 1. 退避序列
        var d = new ServiceSupervisor("calc", _ => Task.FromResult(true), null, new SupervisorOptions());
        var seq = Enumerable.Range(1, 7).Select(i => d.DelayFor(i).TotalSeconds).ToArray();
        Check("默认退避 1,2,4,8,16,30,30 秒", seq.SequenceEqual(new double[] { 1, 2, 4, 8, 16, 30, 30 }), seq);

        // 2. 进程意外退出 → 退避后重启 → 恢复
        {
            var events = new ConcurrentQueue<string>();
            Process? cur = StartChild(800, 3);
            var sup = new ServiceSupervisor("svc-A", async ct => { cur = StartChild(3000, 0); await Task.Delay(100, ct); return !cur.HasExited; },
                                            null, fast, s => events.Enqueue(s));
            int recoveredAt = 0; var sw = Stopwatch.StartNew(); TimeSpan firstDelay = default;
            sup.Restarting += (n, delay, why) => { if (n == 1) firstDelay = delay; events.Enqueue($"Restarting#{n} {delay.TotalMilliseconds}ms {why}"); };
            sup.Recovered += n => recoveredAt = n;
            var p0 = cur; await p0.WaitForExitAsync();
            var ok = await sup.NotifyExitAsync(p0.ExitCode);
            Check("意外退出后自动重启并恢复", ok && recoveredAt == 1 && firstDelay.TotalMilliseconds == 200 && !cur!.HasExited,
                  new { exit = p0.ExitCode, recoveredAt, firstDelayMs = firstDelay.TotalMilliseconds, newPid = cur!.Id != p0.Id, ms = sw.ElapsedMilliseconds, log = events.ToArray() });
            sup.Dispose();
            await cur.WaitForExitAsync();
        }

        // 3. 每次重启后都马上退出 → 指数退避 → 达到上限放弃（不无限重启）
        {
            var delays = new ConcurrentQueue<double>(); string? gaveUp = null; int restarts = 0;
            ServiceSupervisor? sup = null;
            sup = new ServiceSupervisor("svc-B", async ct =>
            {
                Interlocked.Increment(ref restarts);
                var p = StartChild(300, 5);
                await p.WaitForExitAsync(ct);
                var code = p.ExitCode;
                _ = Task.Run(async () => { await Task.Delay(150); await sup!.NotifyExitAsync(code); });   // 崩溃循环：退出事件再次触发
                return true;
            }, null, fast);
            sup.Restarting += (n, delay, _) => delays.Enqueue(delay.TotalMilliseconds);
            sup.GaveUp += why => gaveUp = why;
            await sup.NotifyExitAsync(5);
            var end = DateTime.UtcNow.AddSeconds(30);
            while (gaveUp == null && DateTime.UtcNow < end) await Task.Delay(100);
            Check("崩溃循环：指数退避并在上限后放弃", gaveUp != null && sup.HasGivenUp && restarts == 3 && delays.SequenceEqual(new double[] { 200, 400, 700 }),
                  new { restarts, delays = delays.ToArray(), gaveUp });
            var again = await sup.NotifyExitAsync(5);
            Check("放弃后不再自动重启（需人工处理）", !again && restarts == 3, new { restarts });
            sup.Reset();
            Check("手动重新启动后计数清零", !sup.HasGivenUp && sup.RestartsInWindow == 0);
        }

        // 4. 单飞：同时多次触发只重启一次
        {
            int calls = 0;
            var sup = new ServiceSupervisor("svc-C", async ct => { Interlocked.Increment(ref calls); await Task.Delay(500, ct); return true; }, null, fast);
            var tasks = Enumerable.Range(0, 5).Select(_ => sup.RecoverAsync("并发触发")).ToArray();
            var rs = await Task.WhenAll(tasks);
            Check("并发触发只重启一次（单飞）", calls == 1 && rs.Count(x => x) == 1, new { calls, results = rs });
        }

        // 5. 健康探针：连续失败 3 次才恢复，恢复后探针转为成功
        {
            bool healthy = false; int probes = 0, restarts = 0; int recovered = 0;
            var sup = new ServiceSupervisor("svc-D", ct => { Interlocked.Increment(ref restarts); healthy = true; return Task.FromResult(true); },
                                            ct => { Interlocked.Increment(ref probes); return Task.FromResult(healthy); }, fast);
            sup.Recovered += n => recovered = n;
            sup.StartProbing();
            var end = DateTime.UtcNow.AddSeconds(10);
            while (recovered == 0 && DateTime.UtcNow < end) await Task.Delay(50);
            int probesAtRecover = probes;
            await Task.Delay(1000);
            sup.Dispose();
            Check("探针连续失败 3 次触发恢复，之后不再重启", recovered == 1 && restarts == 1 && probesAtRecover >= 3, new { probesAtRecover, probesTotal = probes, restarts });
        }

        // 6. MCP 协议级 ping（对隔离实例）
        var portS = Environment.GetEnvironmentVariable("ZVFIX_PORT"); var token = Environment.GetEnvironmentVariable("ZVFIX_TOKEN");
        if (int.TryParse(portS, out int port) && !string.IsNullOrEmpty(token))
        {
            using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            bool good = await McpProbe.PingAsync(port, token, cts.Token);
            bool badTok = await McpProbe.PingAsync(port, "wrong-token-for-probe-test-000000", cts.Token);
            int freePort = 1; for (int p = 18900; p < 18990; p++) if (!McpProbe.IsListening(p)) { freePort = p; break; }
            bool noSrv = await McpProbe.PingAsync(freePort, token, cts.Token);
            Check("MCP ping：正确 Token 成功、错误 Token 失败、端口无服务失败", good && !badTok && !noSrv, new { good, badTok, noSrv, listening = McpProbe.IsListening(port) });
        }
        else Check("MCP ping（未提供隔离实例）", false, "缺少 ZVFIX_PORT / ZVFIX_TOKEN");

        Console.OutputEncoding = System.Text.Encoding.UTF8;
        Console.WriteLine(JsonSerializer.Serialize(new { ok = _allOk, results = Results }, new JsonSerializerOptions { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping }));
        Environment.ExitCode = _allOk ? 0 : 1;
    }
}
