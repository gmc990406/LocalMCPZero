using Microsoft.Data.Sqlite;
using ZERO.Services;

string root=StoragePaths.Root;
if (string.IsNullOrEmpty(Environment.GetEnvironmentVariable("ZERO_DATA_ROOT"))) throw new Exception("Set an isolated ZERO_DATA_ROOT");
string legacy=Path.Combine(Path.GetDirectoryName(root)!,"legacy-fixture");
Directory.CreateDirectory(legacy);
File.WriteAllText(Path.Combine(legacy,"settings.json"),"{\"Token\":\"TEST_ONLY_123456789012345678901234\",\"Mode\":\"full\",\"Workspace\":\"C:/business-project\"}");
using var source=new SqliteConnection("Data Source="+Path.Combine(legacy,"history.db"));source.Open();
using (var command=source.CreateCommand()) { command.CommandText="PRAGMA journal_mode=WAL; CREATE TABLE sample(value TEXT); INSERT INTO sample VALUES('from-wal');";command.ExecuteNonQuery(); }
string capture=Path.Combine(legacy,"jobs/ui_captures");Directory.CreateDirectory(capture);File.WriteAllText(Path.Combine(capture,"proof.png"),"capture fixture");
using (var governance=new SqliteConnection("Data Source="+Path.Combine(legacy,"governance.db")))
{
    governance.Open(); using var command=governance.CreateCommand();
    command.CommandText="CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT); INSERT INTO settings VALUES('liantiao.workroot',$old); CREATE TABLE liantiao_tasks(worktree TEXT,output_path TEXT); INSERT INTO liantiao_tasks VALUES($wt,$out)";
    command.Parameters.AddWithValue("$old",Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),"notion-work"));
    command.Parameters.AddWithValue("$wt",Path.Combine(legacy,"jobs/liantiao/wt/T-1"));command.Parameters.AddWithValue("$out",Path.Combine(legacy,"jobs/T-1.out"));command.ExecuteNonQuery();
}
StoragePaths.MigrateLegacy(legacy);
if (!File.Exists(Path.Combine(root,"captures/ui/proof.png"))) throw new Exception("Capture migration failed");
if (AppSettings.Load().Token!="TEST_ONLY_123456789012345678901234" || AppSettings.Load().Mode!="full") throw new Exception("Settings/token not preserved");
using var target=new SqliteConnection("Data Source="+Path.Combine(StoragePaths.SystemDir,"history.db"));target.Open();
using (var command=target.CreateCommand()) { command.CommandText="SELECT value FROM sample"; if ((string?)command.ExecuteScalar()!="from-wal") throw new Exception("WAL-aware backup lost data"); }
if (!File.Exists(Path.Combine(legacy,"history.db"))) throw new Exception("Original removed before cutover");
using (var governance=new SqliteConnection("Data Source="+Path.Combine(StoragePaths.SystemDir,"governance.db")))
{
    governance.Open();using var command=governance.CreateCommand();command.CommandText="SELECT value FROM settings WHERE key='liantiao.workroot'";
    if ((string?)command.ExecuteScalar()!=Path.Combine(root,"work","default")) throw new Exception("Work-root migration failed");
    command.CommandText="SELECT worktree FROM liantiao_tasks";
    if (!((string?)command.ExecuteScalar())!.StartsWith(Path.Combine(root,"work","jobs"))) throw new Exception("Task-path migration failed");
}
using (var command=target.CreateCommand()) { command.CommandText="INSERT INTO sample VALUES('new-root-only')";command.ExecuteNonQuery(); }
StoragePaths.MigrateLegacy(legacy);
using (var command=target.CreateCommand()) { command.CommandText="SELECT count(*) FROM sample"; if ((long)command.ExecuteScalar()! !=2) throw new Exception("Existing new data overwritten"); }
if (!StoragePaths.RetireLegacy().Contains("隔离")) throw new Exception("Test retirement isolation failed");
Console.WriteLine("PASS: executable-relative layout, settings/token preservation, WAL-aware SQLite backup, capture migration, source retention, idempotency and isolated retirement");
