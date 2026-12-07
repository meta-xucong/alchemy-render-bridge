using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.WinForms;

internal static class TestRenderBridgeLifecycle
{
    private static void CheckIcon(Icon actual, string source)
    {
        if (actual == null) throw new InvalidOperationException("Missing application icon.");
        using (var expected = new Icon(source, actual.Size))
        using (var left = actual.ToBitmap())
        using (var right = expected.ToBitmap())
        {
            int samples = 0, difference = 0;
            for (int y = 0; y < right.Height; y += 2)
            for (int x = 0; x < right.Width; x += 2)
            {
                Color reference = right.GetPixel(x, y);
                if (reference.A < 224) continue;
                Color actualPixel = left.GetPixel(x, y);
                difference += Math.Abs(reference.R - actualPixel.R) + Math.Abs(reference.G - actualPixel.G) +
                              Math.Abs(reference.B - actualPixel.B);
                samples += 3;
            }
            if (samples == 0 || difference / samples > 10)
                throw new InvalidOperationException("The manager did not load the packaged RenderBridge icon.");
        }
    }

    private static async Task CheckDashboard(WebView2 view, string element)
    {
        await CheckPage(view, "!!document.getElementById('" + element + "')", element);
    }

    private static async Task CheckCodexGate(Type type, Form window, WebView2 view, string selector)
    {
        const BindingFlags flags = BindingFlags.Instance | BindingFlags.NonPublic;
        var display = type.GetMethod("DisplayCodexAccountStatus", flags);
        var reportType = display.GetParameters()[0].ParameterType;
        Action<string, bool> show = (status, canPoll) =>
        {
            var report = Activator.CreateInstance(reportType, true);
            reportType.GetField("Status", flags).SetValue(report, status);
            reportType.GetField("CanPoll", flags).SetValue(report, canPoll);
            reportType.GetField("Connected", flags).SetValue(report, true);
            reportType.GetField("Account", flags).SetValue(report, status == "login_required" ? "signed_out" : "signed_in");
            reportType.GetField("Quota", flags).SetValue(report, status == "ready" ? "available" : "unknown");
            reportType.GetField("Stage", flags).SetValue(report, "quota");
            reportType.GetField("Error", flags).SetValue(report, status == "retrying" ? "timeout" : "");
            display.Invoke(window, new[] { report });
        };
        var notice = (Label)type.GetField("codexAccountNotice", flags).GetValue(window);
        var account = (Button)type.GetField("codexAccountButton", flags).GetValue(window);
        var timer = (Timer)type.GetField("nodeStatusTimer", flags).GetValue(window);
        string badge = "document.querySelector('" + selector + "')";
        await CheckPage(view, "document.readyState === 'complete' && !!" + badge +
            " && document.documentElement.hasAttribute('data-renderbridge')" +
            " && !document.documentElement.hasAttribute('data-rb-codex-blocked')",
            "initial worker status " + selector);
        timer.Stop();
        try
        {
            show("login_required", false);
            if (!notice.Visible || !notice.Text.Contains("当前无法生图") || !notice.Text.Contains("节点 Codex 未登录") ||
                notice.BackColor.R <= notice.BackColor.G || notice.ForeColor.R <= notice.ForeColor.G)
                throw new InvalidOperationException("The red Codex sign-in warning is missing.");
            await CheckPage(view, "getComputedStyle(" + badge + ").display === 'none'", "blocked worker " + selector);

            show("retrying", false);
            if (!notice.Visible || !notice.Text.Contains("正在重试") || !account.Text.Contains("正在重试") || account.Enabled)
                throw new InvalidOperationException("A transient failure should retry without offering sign-in.");
            await CheckPage(view, "getComputedStyle(" + badge + ").display === 'none'", "retrying worker " + selector);

            show("retrying", true);
            if (!notice.Text.Contains("读取额度超时") || !notice.Text.Contains("上次结果仍有效") ||
                !account.Text.Contains("可接单"))
                throw new InvalidOperationException("A fresh proof must be shown during a retry.");
            await CheckPage(view, "getComputedStyle(" + badge + ").display !== 'none'", "fresh cached proof " + selector);

            show("waiting_heartbeat", false);
            if (!notice.Text.Contains("核验已通过") || !account.Text.Contains("正在同步"))
                throw new InvalidOperationException("A verified account awaiting the node heartbeat should be shown as synchronizing.");
            await CheckPage(view, "getComputedStyle(" + badge + ").display === 'none'", "waiting for heartbeat " + selector);

            show("ready", true);
            if (!notice.Visible || !notice.Text.Contains("连接 已连接 · 账号 已登录 · 额度 可用"))
                throw new InvalidOperationException("The node connection, account and quota labels are missing.");
            await CheckPage(view, "getComputedStyle(" + badge + ").display !== 'none'", "ready worker " + selector);
            Console.WriteLine("Verified Codex warning and recovery for " + selector);
        }
        finally
        {
            show("simulation", true);
            timer.Start();
        }
    }

    private static async Task CheckPage(WebView2 view, string condition, string label)
    {
        var time = Stopwatch.StartNew();
        while (time.Elapsed < TimeSpan.FromSeconds(45))
        {
            if (view.CoreWebView2 != null)
            {
                var result = await view.CoreWebView2.ExecuteScriptAsync(condition);
                if (result == "true") return;
            }
            await Task.Delay(200);
        }
        string state = view.CoreWebView2 == null ? "" : await view.CoreWebView2.ExecuteScriptAsync(
            "document.querySelector('[role=alert]')?.textContent || document.title");
        throw new InvalidOperationException("The dashboard never loaded: " + label + " (" + state + ")");
    }

    [STAThread]
    private static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        string folder = AppDomain.CurrentDomain.BaseDirectory;
        var profile = File.ReadAllText(Path.Combine(folder, "takeover.json"));
        var config = new JavaScriptSerializer().DeserializeObject(profile) as System.Collections.IDictionary;
        if (!Object.Equals(config["Mode"], "simulation")) return 2;
        Type type = Assembly.LoadFrom(Path.Combine(folder, "RenderBridge.exe")).GetType("RenderBridgeLauncher", true);
        var flags = BindingFlags.Instance | BindingFlags.NonPublic;
        using (var window = (Form)Activator.CreateInstance(type, true))
        {
            window.ShowInTaskbar = false;
            window.StartPosition = FormStartPosition.Manual;
            window.Location = new Point(-2500, -2500);
            var tray = (NotifyIcon)type.GetField("trayIcon", flags).GetValue(window);
            var items = tray.ContextMenuStrip.Items.OfType<ToolStripMenuItem>().ToArray();
            var open = items.Single(item => item.Text == "打开 Alchemy 状态页");
            var exit = items.Single(item => item.Text == "退出 RenderBridge");
            var view = (WebView2)type.GetField("webView", flags).GetValue(window);
            Exception failure = null;
            window.Shown += async delegate
            {
                try
                {
                    string logo = Path.Combine(folder, "RenderBridge.ico");
                    if (File.Exists(logo))
                    {
                        CheckIcon(window.Icon, logo);
                        CheckIcon(tray.Icon, logo);
                    }
                    await CheckDashboard(view, "node");
                    await CheckCodexGate(type, window, view, ".rb-node-status > .rb-badge");
                    var provider = (Button)type.GetField("sub2ApiPageButton", flags).GetValue(window);
                    provider.PerformClick();
                    await CheckDashboard(view, "provider-worker");
                    await CheckCodexGate(type, window, view, "#provider-worker");
                    if (args.Length > 1)
                    {
                        const string link = "document.querySelector('a[href=\"/binding/\"]')";
                        await CheckPage(view, "!!" + link, "provider binding entry");
                        await view.CoreWebView2.ExecuteScriptAsync(link + ".click()");
                        const string form = "document.querySelector('form[action=\"/binding/provider\"]')";
                        if (args[1] == "enroll")
                        {
                            await CheckDashboard(view, "node-code");
                            var code = new JavaScriptSerializer().Serialize(File.ReadAllText(args[2]).Trim());
                            await view.CoreWebView2.ExecuteScriptAsync(
                                "document.getElementById('node-code').value=" + code + ";" +
                                form + ".querySelector('[name=consent]').checked=true;" + form + ".requestSubmit()");
                            await CheckPage(view, "!!" + form + " && !document.getElementById('node-code')", "interrupted enrollment");
                        }
                        else
                        {
                            await CheckPage(view, "!!" + form + " && !document.getElementById('node-code')", "resume without node code");
                            await view.CoreWebView2.ExecuteScriptAsync(form + ".requestSubmit()");
                            await CheckPage(view, "!!document.querySelector('p.success')", "confirmed binding");
                            view.CoreWebView2.Reload();
                            await CheckPage(view, "!!document.querySelector('p.success')", "confirmed binding after refresh");
                        }
                    }
                    window.Close();
                    if (window.Visible || window.IsDisposed || !tray.Visible)
                        throw new InvalidOperationException("The window close button must hide to the tray.");
                    open.PerformClick();
                    if (!window.Visible)
                        throw new InvalidOperationException("The tray Open command must restore the window.");
                    window.Close();
                    if (window.Visible || window.IsDisposed || !tray.Visible)
                        throw new InvalidOperationException("The manager must stay alive after closing the window again.");
                    File.WriteAllText(args[0], "both dashboards loaded and window hidden to tray");
                    var deadline = DateTime.UtcNow.AddSeconds(45);
                    while (!File.Exists(args[0] + ".close") && DateTime.UtcNow < deadline) await Task.Delay(100);
                    if (!File.Exists(args[0] + ".close")) throw new TimeoutException("The fixture did not close the window.");
                }
                catch (Exception error) { failure = error; }
                finally { if (!window.IsDisposed) exit.PerformClick(); }
            };
            Application.Run(window);
            if (failure == null) return 0;
            Console.Error.WriteLine(failure);
            return 1;
        }
    }
}
