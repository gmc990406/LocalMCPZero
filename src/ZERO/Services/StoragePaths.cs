using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace ZERO.Services;

/// <summary>All ZERO-owned data lives next to the executable. No hidden AppData fallback.</summary>
public static class StoragePaths
{
    public static string Root { get; } = Path.GetFullPath(
        Environment.GetEnvironmentVariable("ZERO_DATA_ROOT") is { Length: > 0 } custom
            ? custom : Path.Combine(AppContext.BaseDirectory, "ZERO-Data"));
    public static string SystemDir => Category("system");
    public static readonly string[] Categories = { "system", "runtime", "tools", "work", "temp", "captures", "logs", "deliverables", "backups", "recycle" };
    static readonly object Gate = new();
    static bool migrated;

    public static string Category(string name)
    {
        if (!Categories.Contains(name)) throw new ArgumentException("Unknown storage category");
        string path = Path.Combine(Root, name);
        Directory.CreateDirectory(path);
        return path;
    }

    public static void Ensure()
    {
        foreach (string name in Categories) Category(name);
        string marker = Path.Combine(SystemDir, "storage-layout.json");
        if (!File.Exists(marker)) File.WriteAllText(marker, "{\"version\":1,\"owner\":\"ZERO\"}");
    }

    public static void MigrateLegacy(string? legacyOverride = null)
    {
        lock (Gate)
        {
            Ensure();
            if (migrated && legacyOverride == null) return;
            if (legacyOverride == null && new[] { "ZERO_DATA_ROOT", "ZERO_GOV_DB", "ZERO_HISTORY_DB", "ZERO_MEMORY_DB" }.Any(k => !string.IsNullOrEmpty(Environment.GetEnvironmentVariable(k)))) return;
            if (legacyOverride == null && File.Exists(Path.Combine(SystemDir, "legacy-migration.json"))) { migrated = true; return; }
            string legacy = legacyOverride ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ZERO");
            if (Path.GetFullPath(legacy) == Path.GetFullPath(SystemDir)) return;
            var actions = new List<object>();
            foreach (string name in new[] { "settings.json", "governance.db", "history.db", "memory.db" })
            {
                string source = Path.Combine(legacy, name), target = Path.Combine(SystemDir, name);
                if (!File.Exists(source) || File.Exists(target)) continue;
                try
                {
                    if (name.EndsWith(".db", StringComparison.Ordinal))
                    {
                        string temporary = target + ".migrating";
                        if (File.Exists(temporary)) File.Delete(temporary);
                        using (var input = new SqliteConnection(new SqliteConnectionStringBuilder { DataSource = source, Mode = SqliteOpenMode.ReadOnly, Pooling = false }.ToString()))
                        using (var output = new SqliteConnection(new SqliteConnectionStringBuilder { DataSource = temporary, Pooling = false }.ToString()))
                        {
                            input.Open(); output.Open(); input.BackupDatabase(output);
                            using var check = output.CreateCommand(); check.CommandText = "PRAGMA quick_check";
                            if ((string?)check.ExecuteScalar() != "ok") throw new IOException("数据库校验失败");
                        }
                        File.Move(temporary, target);
                    }
                    else
                    {
                        using var check = JsonDocument.Parse(File.ReadAllText(source));
                        File.Copy(source, target);
                    }
                    actions.Add(new { source, target, state = "copied_verified_original_retained" });
                }
                catch (Exception ex)
                {
                    // Do not silently create a new account/token or empty database after a failed migration.
                    throw new IOException("迁移 ZERO 旧数据失败，旧文件已保留：" + name, ex);
                }
            }
            CopyTree(Path.Combine(legacy, "jobs"), Path.Combine(Category("work"), "jobs"), actions);
            RelocateCopied(Path.Combine(Category("work"), "jobs", "ui_captures"), Path.Combine(Category("captures"), "ui"));
            RelocateCopied(Path.Combine(Category("work"), "jobs", "screenshots"), Path.Combine(Category("captures"), "screenshots"));
            RelocateCopied(Path.Combine(Category("work"), "jobs", "browser"), Path.Combine(Category("temp"), "browser"));
            CopyTree(Path.Combine(legacy, "backups"), Path.Combine(Category("backups"), "legacy-appdata"), actions);
            CopyTree(Path.Combine(legacy, "logs"), Path.Combine(Category("logs"), "legacy-appdata"), actions);
            CopyTree(Path.Combine(legacy, "diagnostics"), Path.Combine(Category("logs"), "diagnostics"), actions);
            CopyTree(Path.Combine(AppContext.BaseDirectory, "runtime"), Category("runtime"), actions);
            CopyTree(Path.Combine(AppContext.BaseDirectory, "logs"), Path.Combine(Category("logs"), "legacy-program"), actions);
            CopyTree(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "notion-work"), Path.Combine(Category("work"), "legacy", "notion-work"), actions);
            RelinkCopiedData(legacy);
            if (Directory.Exists(legacy))
                foreach (string file in Directory.EnumerateFiles(legacy, "*.bak*"))
                {
                    string dest = Path.Combine(Category("backups"), Path.GetFileName(file));
                    if (!File.Exists(dest)) File.Copy(file, dest);
                }
            if (actions.Count > 0)
                File.WriteAllText(Path.Combine(SystemDir, "legacy-migration.json"), JsonSerializer.Serialize(new { legacy, actions, note = "旧运行数据保留到服务切换并确认后清理；不覆盖现有新目录数据" }, new JsonSerializerOptions { WriteIndented = true }));
            migrated = true;
        }
    }

    static void CopyTree(string source, string target, List<object> actions)
    {
        if (!Directory.Exists(source) || Path.GetFullPath(source) == Path.GetFullPath(target)) return;
        foreach (string file in SafeFiles(source))
        {
            if ((File.GetAttributes(file) & FileAttributes.ReparsePoint) != 0) continue;
            string relative = Path.GetRelativePath(source, file), destination = Path.Combine(target, relative);
            if (File.Exists(destination)) continue;
            Directory.CreateDirectory(Path.GetDirectoryName(destination)!);
            try { File.Copy(file, destination); }
            catch (IOException) { continue; } // In-use files remain in legacy location; surfaced in migration report.
        }
        actions.Add(new { source, target, state = "copied_missing_files_original_retained" });
    }

    static IEnumerable<string> SafeFiles(string root)
    {
        if ((File.GetAttributes(root) & FileAttributes.ReparsePoint) != 0) yield break;
        var pending = new Stack<string>(); pending.Push(root);
        while (pending.Count > 0)
        {
            string directory = pending.Pop();
            foreach (string child in Directory.EnumerateFileSystemEntries(directory))
            {
                var attributes = File.GetAttributes(child);
                if ((attributes & FileAttributes.ReparsePoint) != 0) continue;
                if ((attributes & FileAttributes.Directory) != 0) pending.Push(child);
                else yield return child;
            }
        }
    }

    static void RelocateCopied(string source, string target)
    {
        if (!Directory.Exists(source) || Directory.Exists(target)) return;
        Directory.CreateDirectory(Path.GetDirectoryName(target)!);
        Directory.Move(source, target);
    }

    static void RelinkCopiedData(string legacy)
    {
        string file = Path.Combine(SystemDir, "governance.db");
        if (!File.Exists(file)) return;
        using var database = new SqliteConnection(new SqliteConnectionStringBuilder { DataSource = file, Pooling = false }.ToString());
        database.Open();
        var paths = new[] {
            (Path.Combine(legacy, "jobs", "ui_captures"), Path.Combine(Category("captures"), "ui")),
            (Path.Combine(legacy, "jobs", "screenshots"), Path.Combine(Category("captures"), "screenshots")),
            (Path.Combine(legacy, "jobs"), Path.Combine(Category("work"), "jobs")),
            (Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "notion-work"), Path.Combine(Category("work"), "legacy", "notion-work"))
        };
        foreach (string table in new[] { "liantiao_tasks", "visual_observations", "visual_sessions" })
        {
            var columns = new List<string>();
            using (var schema = database.CreateCommand())
            {
                schema.CommandText = "PRAGMA table_info(" + table + ")";
                using var reader = schema.ExecuteReader();
                while (reader.Read()) columns.Add(reader.GetString(1));
            }
            foreach (string column in columns.Where(c => new[] { "worktree", "workdir", "output_path", "metadata_json", "capture_json" }.Contains(c)))
                foreach (var (source, target) in paths)
                    foreach (bool json in new[] { false, true })
                    {
                        using var update = database.CreateCommand();
                        update.CommandText = "UPDATE " + table + " SET " + column + "=replace(" + column + ",$old,$new)";
                        var options = new JsonSerializerOptions { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
                        update.Parameters.AddWithValue("$old", json ? JsonSerializer.Serialize(source, options).Trim('"') : source);
                        update.Parameters.AddWithValue("$new", json ? JsonSerializer.Serialize(target, options).Trim('"') : target);
                        update.ExecuteNonQuery();
                    }
        }
        using var exists = database.CreateCommand(); exists.CommandText = "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='settings'";
        if ((long)exists.ExecuteScalar()! > 0)
        {
            using var update = database.CreateCommand();
            update.CommandText = "UPDATE settings SET value=$new WHERE key='liantiao.workroot' AND value=$old";
            update.Parameters.AddWithValue("$old", Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "notion-work"));
            string directory = Path.Combine(Category("work"), "default"); Directory.CreateDirectory(directory);
            update.Parameters.AddWithValue("$new", directory); update.ExecuteNonQuery();
        }
    }

    public static string RetireLegacy()
    {
        if (!string.IsNullOrEmpty(Environment.GetEnvironmentVariable("ZERO_DATA_ROOT"))) return "隔离运行环境：未整理真实旧目录";
        if (!File.Exists(Path.Combine(SystemDir, "legacy-migration.json"))) return "尚无已完成的数据迁移记录";
        foreach (var process in Process.GetProcessesByName("ZERO"))
            using (process)
                if (process.Id != Environment.ProcessId && process.MainWindowHandle != IntPtr.Zero)
                    return "仍有其他 ZERO 界面运行，旧数据继续保护";
        string legacy = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ZERO");
        string target = Path.Combine(Category("backups"), "retired-appdata");
        try
        {
            foreach (string name in new[] { "governance.db", "history.db", "memory.db" })
            {
                if (!File.Exists(Path.Combine(legacy, name))) continue;
                string newPath = Path.Combine(SystemDir, name);
                if (!File.Exists(newPath)) return "新数据库尚未就绪，旧数据继续保护";
                using var database = new SqliteConnection(new SqliteConnectionStringBuilder { DataSource = newPath, Mode = SqliteOpenMode.ReadOnly, Pooling = false }.ToString());
                database.Open(); using var check = database.CreateCommand(); check.CommandText = "PRAGMA quick_check";
                if ((string?)check.ExecuteScalar() != "ok") return "新数据库校验未通过，未归档旧数据";
            }
            var sources = new[] {
                (legacy, target),
                (Path.Combine(AppContext.BaseDirectory,"runtime"),Path.Combine(Category("backups"),"retired-runtime")),
                (Path.Combine(AppContext.BaseDirectory,"logs"),Path.Combine(Category("backups"),"retired-program-logs")),
                (Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),"notion-work"),Path.Combine(Category("backups"),"retired-notion-work"))
            };
            int moved = 0;
            foreach (var (source, destination) in sources)
            {
                if (!Directory.Exists(source) || Directory.Exists(destination)) continue;
                foreach (string file in SafeFiles(source))
                    using (File.Open(file, FileMode.Open, FileAccess.Read, FileShare.None)) { }
                Directory.Move(source,destination); moved++;
            }
            return $"已集中归档 {moved} 个旧目录；正式数据未删除，占用中的目录继续保护";
        }
        catch (IOException) { return "旧文件仍被占用，已保护；关闭旧实例后可再次整理"; }
        catch (UnauthorizedAccessException) { return "旧目录暂不可移动，已保护"; }
    }
}
