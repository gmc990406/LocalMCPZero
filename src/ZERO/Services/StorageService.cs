using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace ZERO.Services;

public static class StorageService
{
    public static async Task<JsonElement> CallAsync(string action, object? request = null)
    {
        var environment = new EnvironmentSetup();
        string script = Path.Combine(environment.RuntimeDir, "zero_storage.py");
        if (!File.Exists(script))
        {
            using var embedded = typeof(StorageService).Assembly.GetManifestResourceStream("zero_storage.py")
                ?? throw new IOException("缺少数据管理模块");
            string temporary = script + ".tmp";
            using (var scriptFile = File.Create(temporary)) embedded.CopyTo(scriptFile);
            File.Move(temporary, script, true);
        }
        string python = Environment.GetEnvironmentVariable("ZERO_STORAGE_PYTHON") ?? environment.PythonExe;
        if (!File.Exists(python)) python = "python";
        var start = new ProcessStartInfo(python)
        {
            UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8,
            WorkingDirectory = StoragePaths.Root,
        };
        start.ArgumentList.Add(script);
        start.ArgumentList.Add("--root"); start.ArgumentList.Add(StoragePaths.Root);
        start.ArgumentList.Add("--action"); start.ArgumentList.Add(action);
        foreach (string key in new[] { "TEMP", "TMP", "TMPDIR" }) start.Environment[key] = StoragePaths.Category("temp");
        start.Environment["PYTHONPYCACHEPREFIX"] = Path.Combine(StoragePaths.Category("temp"), "python-cache");
        start.Environment["PYTHONIOENCODING"] = "utf-8";
        start.Environment["ZERO_HOST_PID"] = Environment.ProcessId.ToString();
        using var process = Process.Start(start) ?? throw new IOException("无法启动数据管理服务");
        await process.StandardInput.WriteLineAsync(JsonSerializer.Serialize(request ?? new { }));
        process.StandardInput.Close();
        Task<string> output = process.StandardOutput.ReadToEndAsync(), errors = process.StandardError.ReadToEndAsync();
        // A large directory can take minutes to delete. The UI stays responsive and
        // shows an indeterminate operation card while this subprocess is working.
        int seconds = action is "change" or "batch_change" or "gc" ? 600 : action is "list" or "batch_preview" ? 180 : 60;
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(seconds));
        try { await process.WaitForExitAsync(timeout.Token); }
        catch (OperationCanceledException)
        {
            try { process.Kill(true); } catch { }
            throw new IOException(action is "change" or "batch_change" or "gc"
                ? "文件整理超时，操作可能部分完成；请先刷新目录核对，再决定是否重试"
                : "数据扫描超时；没有执行清理，请稍后重试");
        }
        string text = await output;
        if (string.IsNullOrWhiteSpace(text)) throw new IOException("数据管理服务不可用，请先准备 Python 运行环境");
        using var document = JsonDocument.Parse(text);
        JsonElement result = document.RootElement.Clone();
        if (!result.GetProperty("ok").GetBoolean())
            throw new IOException(result.TryGetProperty("message", out var message) ? message.GetString() : "操作未完成");
        return result;
    }

    public static void Open(string path)
    {
        if (File.Exists(path)) Process.Start("explorer.exe", "/select,\"" + path + "\"");
        else if (Directory.Exists(path)) Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });
    }
}
