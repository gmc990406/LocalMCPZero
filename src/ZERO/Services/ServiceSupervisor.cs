using System;
using System.Collections.Generic;
using System.Net.Http;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace ZERO.Services;

/// <summary>自愈参数：退避、次数上限、健康探针（mcp.health_recovery）</summary>
public sealed class SupervisorOptions
{
    public int MaxRestarts { get; init; } = 5;                              // 窗口期内最多自动重启次数，超过后放弃并报错
    public TimeSpan Window { get; init; } = TimeSpan.FromMinutes(10);
    public TimeSpan BaseDelay { get; init; } = TimeSpan.FromSeconds(1);     // 第 n 次重启前等待 BaseDelay·2^(n-1)，最多 MaxDelay
    public TimeSpan MaxDelay { get; init; } = TimeSpan.FromSeconds(30);
    public TimeSpan ProbeInterval { get; init; } = TimeSpan.FromSeconds(10);
    public TimeSpan ProbeTimeout { get; init; } = TimeSpan.FromSeconds(5);
    public int ProbeFailures { get; init; } = 3;                            // 连续几次探针失败才重启
}

/// <summary>
/// 与界面无关的服务监护：进程意外退出或健康探针连续失败时，按指数退避重启；同一时间只有一个重启流程（单实例）；
/// 窗口期内超过次数上限则放弃（GaveUp），由调用方报错，绝不无限重启。
/// </summary>
public sealed class ServiceSupervisor : IDisposable
{
    readonly string _name;
    readonly Func<CancellationToken, Task<bool>> _restart;
    readonly Func<CancellationToken, Task<bool>>? _probe;
    readonly SupervisorOptions _o;
    readonly Action<string>? _log;
    readonly SemaphoreSlim _gate = new(1, 1);
    readonly List<DateTime> _restarts = new();
    readonly object _sync = new();
    CancellationTokenSource _cts = new();
    Task? _probeLoop;
    int _probeFails;

    public event Action<int, TimeSpan, string>? Restarting;   // 第几次、等待时间、原因
    public event Action<int>? Recovered;                       // 第几次重启后恢复
    public event Action<string>? GaveUp;                       // 放弃原因

    public bool IsRecovering => _gate.CurrentCount == 0;
    public bool HasGivenUp { get; private set; }
    public int RestartsInWindow { get { lock (_sync) { Prune(DateTime.UtcNow); return _restarts.Count; } } }
    public string Name => _name;

    public ServiceSupervisor(string name, Func<CancellationToken, Task<bool>> restart, Func<CancellationToken, Task<bool>>? probe = null,
                             SupervisorOptions? options = null, Action<string>? log = null)
    {
        _name = name; _restart = restart; _probe = probe; _o = options ?? new(); _log = log;
    }

    void Prune(DateTime now) => _restarts.RemoveAll(t => now - t > _o.Window);

    public TimeSpan DelayFor(int attempt)
    {
        var ms = _o.BaseDelay.TotalMilliseconds * Math.Pow(2, Math.Max(0, attempt - 1));
        return TimeSpan.FromMilliseconds(Math.Min(ms, _o.MaxDelay.TotalMilliseconds));
    }

    /// <summary>进程意外退出：触发受控重启（已有重启流程时合并为一次）</summary>
    public Task<bool> NotifyExitAsync(int code) => RecoverAsync($"进程意外退出（代码 {code}）");

    public async Task<bool> RecoverAsync(string reason)
    {
        if (HasGivenUp) return false;
        if (!await _gate.WaitAsync(0)) { _log?.Invoke($"{_name}：已有恢复流程在进行，合并本次触发（{reason}）"); return false; }
        var ct = _cts.Token;
        try
        {
            while (!ct.IsCancellationRequested)
            {
                int attempt;
                lock (_sync)
                {
                    Prune(DateTime.UtcNow);
                    attempt = _restarts.Count + 1;
                    if (attempt > _o.MaxRestarts)
                    {
                        HasGivenUp = true;
                        var why = $"{_name} 在 {_o.Window.TotalMinutes:g} 分钟内已自动重启 {_o.MaxRestarts} 次仍不稳定，已停止自愈（最后原因：{reason}）";
                        _log?.Invoke(why);
                        GaveUp?.Invoke(why);
                        return false;
                    }
                    _restarts.Add(DateTime.UtcNow);
                }
                var delay = DelayFor(attempt);
                _log?.Invoke($"{_name}：{reason}，{delay.TotalSeconds:g} 秒后第 {attempt} 次重启");
                Restarting?.Invoke(attempt, delay, reason);
                await Task.Delay(delay, ct);
                bool ok;
                try { ok = await _restart(ct); }
                catch (OperationCanceledException) { throw; }
                catch (Exception ex) { ok = false; _log?.Invoke($"{_name}：第 {attempt} 次重启失败：{ex.Message}"); }
                if (ok)
                {
                    Interlocked.Exchange(ref _probeFails, 0);
                    _log?.Invoke($"{_name}：第 {attempt} 次重启后已恢复");
                    Recovered?.Invoke(attempt);
                    return true;
                }
                reason = "重启后仍未就绪";
            }
            return false;
        }
        catch (OperationCanceledException) { return false; }
        finally { _gate.Release(); }
    }

    /// <summary>开始周期性健康探针（连续 ProbeFailures 次失败才触发重启）</summary>
    public void StartProbing()
    {
        if (_probe == null || _probeLoop != null) return;
        var ct = _cts.Token;
        _probeLoop = Task.Run(async () =>
        {
            while (!ct.IsCancellationRequested)
            {
                try { await Task.Delay(_o.ProbeInterval, ct); } catch (OperationCanceledException) { break; }
                if (IsRecovering || HasGivenUp) continue;
                bool ok;
                using (var t = CancellationTokenSource.CreateLinkedTokenSource(ct))
                {
                    t.CancelAfter(_o.ProbeTimeout);
                    try { ok = await _probe(t.Token); } catch { ok = false; }
                }
                if (ct.IsCancellationRequested) break;
                if (ok) { Interlocked.Exchange(ref _probeFails, 0); continue; }
                int n = Interlocked.Increment(ref _probeFails);
                _log?.Invoke($"{_name}：健康检查失败（连续 {n} 次）");
                if (n >= _o.ProbeFailures)
                {
                    Interlocked.Exchange(ref _probeFails, 0);
                    _ = RecoverAsync($"健康检查连续 {n} 次失败");
                }
            }
        });
    }

    /// <summary>手动停止 / 重新启动服务时调用：停止探针、取消进行中的恢复，清空计数</summary>
    public void Reset()
    {
        _cts.Cancel();
        _cts.Dispose();
        _cts = new CancellationTokenSource();
        _probeLoop = null;
        Interlocked.Exchange(ref _probeFails, 0);
        lock (_sync) _restarts.Clear();
        HasGivenUp = false;
    }

    public void Dispose() { _cts.Cancel(); }
}

/// <summary>MCP 协议级健康探针：向本机 127.0.0.1 的 /mcp 发送带鉴权的 JSON-RPC ping。不记录 Token</summary>
public static class McpProbe
{
    static readonly HttpClient Http = new(new SocketsHttpHandler { UseProxy = false, PooledConnectionLifetime = TimeSpan.FromMinutes(1) })
    { Timeout = Timeout.InfiniteTimeSpan };

    public static async Task<bool> PingAsync(int port, string token, CancellationToken ct)
    {
        try
        {
            using var req = new HttpRequestMessage(HttpMethod.Post, $"http://127.0.0.1:{port}/mcp")
            {
                Content = new StringContent("{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"ping\"}", Encoding.UTF8, "application/json"),
            };
            req.Headers.TryAddWithoutValidation("Authorization", "Bearer " + token);
            req.Headers.TryAddWithoutValidation("Accept", "application/json, text/event-stream");
            req.Headers.TryAddWithoutValidation("User-Agent", "ZERO-HealthProbe/1");
            using var resp = await Http.SendAsync(req, ct);
            if (!resp.IsSuccessStatusCode) return false;
            var body = await resp.Content.ReadAsStringAsync(ct);
            return body.Contains("\"result\"") && body.Contains("\"jsonrpc\"");
        }
        catch { return false; }
    }

    /// <summary>端口是否已释放（重启前确认旧进程不再占用，避免新进程绑定失败或连到旧进程）</summary>
    public static async Task<bool> WaitPortFreeAsync(int port, TimeSpan timeout, CancellationToken ct)
    {
        var end = DateTime.UtcNow + timeout;
        while (DateTime.UtcNow < end)
        {
            if (!IsListening(port)) return true;
            await Task.Delay(200, ct);
        }
        return !IsListening(port);
    }

    public static bool IsListening(int port)
    {
        try
        {
            using var c = new System.Net.Sockets.TcpClient();
            return c.ConnectAsync(System.Net.IPAddress.Loopback, port).Wait(200) && c.Connected;
        }
        catch { return false; }
    }
}
