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
var quick = TunnelLaunch.Quick(8766);
if (quick.Named || quick.Token.Length != 0 || !quick.Arguments.Contains("http://127.0.0.1:8766")) throw new Exception("Quick tunnel plan changed");
if (TunnelLaunch.TryNamed("", "x", out _, out _)) throw new Exception("Named tunnel accepted an empty host");
if (TunnelLaunch.TryNamed("https://abc.trycloudflare.com", new string('a', 40), out _, out var quickHost)) throw new Exception("Named tunnel accepted a quick hostname: " + quickHost);
if (!TunnelLaunch.TryNamed("mcp.example.com", new string('a', 40), out var named, out var namedError)) throw new Exception(namedError);
if (named.PublicOrigin != "https://mcp.example.com" || named.Arguments.Contains(named.Token) || !named.Arguments.Contains("run")) throw new Exception("Named tunnel plan is wrong");
if (!TunnelLaunch.IsConnected("INF Registered tunnel connection connIndex=0")) throw new Exception("Named tunnel ready line was missed");
if (TunnelLaunch.IsConnected("https://foo.trycloudflare.com")) throw new Exception("Quick URL was treated as a named connection");
var funnel = TunnelLaunch.Tailscale(8766);
if (!funnel.IsTailscale || funnel.Named || funnel.Token.Length != 0 || funnel.PublicOrigin != null) throw new Exception("Tailscale plan flags are wrong");
if (funnel.Arguments != "funnel --yes http://127.0.0.1:8766" || funnel.Arguments.Contains("--bg")) throw new Exception("Tailscale plan must stay in the foreground");
if (!TailscaleLaunch.TryParseStatus("{\"BackendState\":\"Running\",\"Self\":{\"DNSName\":\"pc.tailnet.ts.net.\"}}", out var running) || !running.LoggedIn || running.DnsName != "pc.tailnet.ts.net") throw new Exception("Running status was not recognized");
if (!TailscaleLaunch.TryParseStatus("{\"BackendState\":\"NeedsLogin\",\"AuthURL\":\"https://login.tailscale.com/a/abc\"}", out var needs) || needs.LoggedIn || needs.AuthUrl != "https://login.tailscale.com/a/abc") throw new Exception("Login status was parsed wrong");
if (TailscaleLaunch.TryParseStatus("", out _) || TailscaleLaunch.TryParseStatus("not-json", out _)) throw new Exception("Bad status JSON was accepted");
var authKey = "tskey-auth-" + new string('k', 12);
if (!TailscaleLaunch.IsAuthKey(authKey)) throw new Exception("Auth key was rejected");
if (TailscaleLaunch.IsAuthKey("tskey-auth-short") || TailscaleLaunch.IsAuthKey("tskey-api-" + new string('a', 20)) || TailscaleLaunch.IsAuthKey(authKey.Insert(12, " "))) throw new Exception("Auth key check is too loose");
if (TailscaleLaunch.MatchLoginUrl("open https://login.tailscale.com/a/abc.") != "https://login.tailscale.com/a/abc") throw new Exception("Login URL was not extracted");
if (TailscaleLaunch.MatchPublicOrigin("https://desktop.tailnet.ts.net/") != "https://desktop.tailnet.ts.net") throw new Exception("Funnel origin was not extracted");
if (TailscaleLaunch.MatchPublicOrigin("https://foo.trycloudflare.com") != null) throw new Exception("Quick URL was treated as a Funnel origin");
Console.WriteLine("PASS: executable-relative layout, settings/token preservation, WAL-aware SQLite backup, capture migration, source retention, idempotency and isolated retirement");
