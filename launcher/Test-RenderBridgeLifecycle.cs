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
                    var provider = (Button)type.GetField("sub2ApiPageButton", flags).GetValue(window);
                    provider.PerformClick();
                    await CheckDashboard(view, "provider-worker");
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
