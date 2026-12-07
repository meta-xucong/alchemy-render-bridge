using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal sealed class RenderBridgeLauncher : Form
{
#if TAKEOVER_V11
    private const string InstanceName = @"Local\AlchemyRenderBridge.TakeoverManager";
    private readonly TakeoverRuntime takeover;
    private readonly string LocalStatusPageUrl;
    private readonly string ProviderStatsPageUrl;
    private readonly int alchemyStatusPort;
    private DateTime nextWorkerCheck = DateTime.MaxValue;
    private bool exitAllowed;
    private string dashboardStyles = "";
    private bool? alchemyStatusListening;
    private bool showingStatusUnavailable;
    private readonly Button codexAccountButton;
    private readonly Label codexAccountNotice;
    private bool codexLoginPending;
#else
    private const string InstanceName = @"Local\AlchemyRenderBridge.Manager";
    private const string LocalStatusPageUrl = "http://127.0.0.1:8766/";
    private const string ProviderStatsPageUrl = "http://127.0.0.1:8767/";
    private const int alchemyStatusPort = 8766;
#endif
    private readonly string deploymentDirectory;
    private readonly string stackStartupScript;
    private readonly string nodeAgentStartupScript;
    private readonly string providerStatsStartupScript;
    private readonly NotifyIcon trayIcon;
    private readonly Icon applicationIcon;
    private readonly Label pageStatus;
    private readonly Button startStackButton;
    private readonly Button startNodeAgentButton;
    private readonly Button refreshButton;
    private readonly Button alchemyPageButton;
    private readonly Button sub2ApiPageButton;
    private readonly ToolStripMenuItem startNodeMenuItem;
    private readonly System.Windows.Forms.Timer nodeStatusTimer;
    private readonly WebView2 webView;
#if !TAKEOVER_V11
    private Process nodeAgentProcess;
#endif
    private bool exiting;
    private bool pageInitialized;
    private bool nodeStartPending;
    private bool showingProviderStatsPage;

    private RenderBridgeLauncher()
    {
        deploymentDirectory = AppDomain.CurrentDomain.BaseDirectory;
#if TAKEOVER_V11
        takeover = new TakeoverRuntime(TakeoverProfile.Read(Path.Combine(deploymentDirectory, "takeover.json")));
        var alchemy = Array.Find(takeover.Routes, route => route.Kind == "pool");
        var statusAddress = new Uri(alchemy.StatusUrl);
        alchemyStatusPort = statusAddress.Port;
        LocalStatusPageUrl = statusAddress.GetLeftPart(UriPartial.Authority) + "/";
        ProviderStatsPageUrl = takeover.ProviderRoute.AutomaticProviderBinding
            ? new Uri(takeover.ProviderRoute.StatusUrl).GetLeftPart(UriPartial.Authority) + "/"
            : "http://127.0.0.1:" + takeover.ProviderViewerPort + "/";
#endif
        stackStartupScript = Path.Combine(deploymentDirectory, "Start-Primary-Bridge-Stack.ps1");
        nodeAgentStartupScript = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "AlchemyRenderBridge", "SharedPool", "Start-SharedPoolNode.ps1");
        providerStatsStartupScript = Path.Combine(deploymentDirectory, "Start-Provider-Stats.ps1");

        Text = "RenderBridge 管理器";
        string logoPath = Path.Combine(deploymentDirectory, "RenderBridge.ico");
        applicationIcon = File.Exists(logoPath) ? new Icon(logoPath) :
            System.Drawing.Icon.ExtractAssociatedIcon(typeof(RenderBridgeLauncher).Assembly.Location);
        if (applicationIcon != null) Icon = applicationIcon;
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.Sizable;
        MaximizeBox = true;
        MinimizeBox = true;
        AutoScaleDimensions = new SizeF(96F, 96F);
        AutoScaleMode = AutoScaleMode.Dpi;
        MinimumSize = new Size(960, 640);
        ClientSize = new Size(1280, 820);
        Font = new Font("Segoe UI", 9F, FontStyle.Regular, GraphicsUnit.Point);
        BackColor = Color.FromArgb(245, 247, 250);

#if TAKEOVER_V11
        BackColor = GlassTheme.Surface;
        Panel toolbar = GlassTheme.CreateToolbar();
        toolbar.Height = 68;
        toolbar.Padding = new Padding(24, 0, 24, 0);
#else
        Panel toolbar = new Panel();
        toolbar.Height = 112;
        toolbar.Padding = new Padding(18, 10, 18, 8);
        toolbar.BackColor = Color.White;
#endif
        toolbar.Dock = DockStyle.Top;

#if !TAKEOVER_V11
        Label title = new Label();
        title.Text = "RenderBridge 管理器";
        title.Location = new Point(18, 10);
        title.Size = new Size(370, 31);
        title.Font = new Font("Segoe UI Semibold", 17F, FontStyle.Bold);
        title.ForeColor = Color.FromArgb(29, 43, 59);
        toolbar.Controls.Add(title);

        Label subtitle = new Label();
        subtitle.Text = "Alchemy 状态 · Sub2API 生图数据（独立显示）";
        subtitle.Location = new Point(20, 43);
        subtitle.Size = new Size(450, 20);
        subtitle.ForeColor = Color.FromArgb(103, 117, 132);
        toolbar.Controls.Add(subtitle);
#endif

        alchemyPageButton = CreateToolbarButton();
#if TAKEOVER_V11
        alchemyPageButton.Text = "Alchemy";
        alchemyPageButton.Size = new Size(98, 36);
#else
        alchemyPageButton.Text = "Alchemy 状态";
        alchemyPageButton.Size = new Size(122, 32);
        alchemyPageButton.Anchor = AnchorStyles.Left | AnchorStyles.Bottom;
#endif
        alchemyPageButton.Click += delegate { ShowAlchemyPage(); };
        toolbar.Controls.Add(alchemyPageButton);

        sub2ApiPageButton = CreateToolbarButton();
#if TAKEOVER_V11
        sub2ApiPageButton.Text = "404token / Sub2API";
        sub2ApiPageButton.Size = new Size(150, 36);
#else
        sub2ApiPageButton.Text = "Sub2API 生图数据";
        sub2ApiPageButton.Size = new Size(132, 32);
        sub2ApiPageButton.Anchor = AnchorStyles.Left | AnchorStyles.Bottom;
#endif
        sub2ApiPageButton.Click += delegate { ShowProviderStatsPage(); };
        toolbar.Controls.Add(sub2ApiPageButton);
        SetActivePageButtons();

        refreshButton = CreateToolbarButton();
        refreshButton.Text = "刷新状态";
        refreshButton.Size = new Size(102, 36);
        refreshButton.Anchor = AnchorStyles.Top;
        StyleSecondaryButton(refreshButton);
        refreshButton.Click += delegate { RefreshPage(); };
        toolbar.Controls.Add(refreshButton);

        startStackButton = CreateToolbarButton();
#if TAKEOVER_V11
        startStackButton.Text = "启动全部";
        startStackButton.Size = new Size(106, 36);
#else
        startStackButton.Text = "启动本地 Bridge";
        startStackButton.Size = new Size(145, 36);
#endif
        startStackButton.Anchor = AnchorStyles.Top;
#if TAKEOVER_V11
        StylePrimaryButton(startStackButton);
        startStackButton.Click += async delegate { await StartManagedWorkersAsync(null); };
#else
        StyleSecondaryButton(startStackButton);
        startStackButton.Click += StartStackButton_Click;
#endif
        toolbar.Controls.Add(startStackButton);

        startNodeAgentButton = CreateToolbarButton();
        startNodeAgentButton.Text = "启动 Alchemy 节点";
        startNodeAgentButton.Size = new Size(130, 36);
        startNodeAgentButton.Anchor = AnchorStyles.Top;
        StylePrimaryButton(startNodeAgentButton);
#if TAKEOVER_V11
        startNodeAgentButton.Click += async delegate
        {
            await StartManagedWorkersAsync(showingProviderStatsPage ? "pull" : "pool");
        };
#else
        startNodeAgentButton.Click += StartNodeAgentButton_Click;
#endif
        toolbar.Controls.Add(startNodeAgentButton);

#if TAKEOVER_V11
        codexAccountButton = CreateToolbarButton();
        codexAccountButton.Size = new Size(148, 36);
        codexAccountButton.Click += async delegate { await SignInToCodexAsync(); };
        toolbar.Controls.Add(codexAccountButton);
        codexAccountNotice = new Label {
            Dock = DockStyle.Top, Height = 54, Padding = new Padding(24, 0, 12, 0),
            Font = new Font(Font, FontStyle.Bold), TextAlign = ContentAlignment.MiddleLeft,
            AccessibleRole = AccessibleRole.Alert, Visible = false
        };
#endif

        pageStatus = new Label();
        pageStatus.Dock = DockStyle.Bottom;
        pageStatus.Height = 27;
        pageStatus.Padding = new Padding(14, 5, 8, 4);
        pageStatus.Text = "Alchemy 状态页正在加载…";
#if TAKEOVER_V11
        pageStatus.ForeColor = GlassTheme.Muted;
        pageStatus.BackColor = GlassTheme.Surface;
#else
        pageStatus.ForeColor = Color.FromArgb(103, 117, 132);
        pageStatus.BackColor = Color.White;
#endif

        webView = new WebView2();
        webView.Dock = DockStyle.Fill;
        webView.CreationProperties = null;
#if TAKEOVER_V11
        webView.DefaultBackgroundColor = GlassTheme.Surface;
#endif
        webView.NavigationCompleted += WebView_NavigationCompleted;

        // Add the fill-docked WebView first so the dock layout reserves space for
        // the top toolbar and bottom status bar instead of covering their content.
        Controls.Add(webView);
        Controls.Add(pageStatus);
#if TAKEOVER_V11
        Controls.Add(codexAccountNotice);
        RefreshCodexAccountStatus();
#endif
        Controls.Add(toolbar);
        toolbar.Resize += delegate { LayoutToolbarButtons(toolbar); };
        LayoutToolbarButtons(toolbar);

        ContextMenuStrip trayMenu = new ContextMenuStrip();
        ToolStripMenuItem openItem = new ToolStripMenuItem("打开 Alchemy 状态页");
        openItem.Click += delegate { ShowWindow(); ShowAlchemyPage(); };
        ToolStripMenuItem sub2ApiItem = new ToolStripMenuItem("打开 Sub2API 生图数据");
        sub2ApiItem.Click += delegate { ShowWindow(); ShowProviderStatsPage(); };
        ToolStripMenuItem startNodeItem = new ToolStripMenuItem("启动 Alchemy 节点");
        startNodeItem.Click += StartNodeAgentButton_Click;
        ToolStripMenuItem refreshItem = new ToolStripMenuItem("刷新状态");
        refreshItem.Click += delegate { ShowWindow(); RefreshPage(); };
        ToolStripMenuItem exitItem = new ToolStripMenuItem("退出 RenderBridge");
        exitItem.Click += delegate { ExitApplication(); };
        trayMenu.Items.Add(openItem);
        trayMenu.Items.Add(sub2ApiItem);
        startNodeMenuItem = startNodeItem;
        trayMenu.Items.Add(startNodeItem);
        trayMenu.Items.Add(refreshItem);
        trayMenu.Items.Add(new ToolStripSeparator());
        trayMenu.Items.Add(exitItem);

        trayIcon = new NotifyIcon();
        trayIcon.Text = "RenderBridge 管理器";
        trayIcon.Icon = applicationIcon ?? SystemIcons.Application;
        trayIcon.ContextMenuStrip = trayMenu;
        trayIcon.Visible = true;
        trayIcon.DoubleClick += delegate { ShowWindow(); };

        nodeStatusTimer = new System.Windows.Forms.Timer();
        nodeStatusTimer.Interval = 2500;
        nodeStatusTimer.Tick += async delegate
        {
            if (exiting) return;
            bool listening = IsLocalStatusPageListening();
            SetNodeStartedState(listening);
#if TAKEOVER_V11
            RefreshCodexAccountStatus();
            if (pageInitialized && !showingProviderStatsPage && alchemyStatusListening != listening)
                OpenAlchemyStatusPage(listening);
            if (pageInitialized && showingProviderStatsPage && showingStatusUnavailable &&
                takeover.ProviderRoute.AutomaticProviderBinding && IsProviderStatsViewerListening())
                ShowProviderStatsPage();
            if (!nodeStartPending && DateTime.UtcNow >= nextWorkerCheck)
                await StartManagedWorkersAsync(null, true);
#else
            await Task.CompletedTask;
#endif
        };
        RefreshNodeButtonState();

        FormClosing += MainForm_FormClosing;
        FormClosed += delegate { if (applicationIcon != null) applicationIcon.Dispose(); };
#if TAKEOVER_V11
        FormClosed += delegate { takeover.Dispose(); };
#endif
        Shown += async delegate
        {
            LayoutToolbarButtons(toolbar);
            nodeStatusTimer.Start();
#if TAKEOVER_V11
            await Task.WhenAll(InitializeWebViewAsync(), StartManagedWorkersAsync(null, true), EnsureProviderStatsViewerAsync());
#else
            await InitializeWebViewAsync();
#endif
        };
    }

    private static Button CreateToolbarButton()
    {
#if TAKEOVER_V11
        return new GlassButton();
#else
        return new Button();
#endif
    }

    private static void StylePrimaryButton(Button button)
    {
#if TAKEOVER_V11
        GlassTheme.ConfigureButton(button, GlassButtonStyle.Primary);
#else
        button.FlatStyle = FlatStyle.Flat;
        button.FlatAppearance.BorderSize = 0;
        button.BackColor = Color.FromArgb(39, 105, 190);
        button.ForeColor = Color.White;
        button.Font = new Font("Segoe UI Semibold", 9.5F, FontStyle.Bold);
        button.Cursor = Cursors.Hand;
#endif
    }

    private static void StyleSecondaryButton(Button button)
    {
#if TAKEOVER_V11
        GlassTheme.ConfigureButton(button, GlassButtonStyle.Secondary);
#else
        button.FlatStyle = FlatStyle.Flat;
        button.FlatAppearance.BorderColor = Color.FromArgb(210, 218, 227);
        button.BackColor = Color.White;
        button.ForeColor = Color.FromArgb(50, 68, 89);
        button.Font = new Font("Segoe UI", 9F);
        button.Cursor = Cursors.Hand;
#endif
    }

    private static void StylePageButton(Button button, bool active)
    {
#if TAKEOVER_V11
        GlassTheme.ConfigureButton(button, active ? GlassButtonStyle.Selected : GlassButtonStyle.Tab);
#else
        button.FlatStyle = FlatStyle.Flat;
        button.FlatAppearance.BorderColor = active
            ? Color.FromArgb(39, 105, 190)
            : Color.FromArgb(210, 218, 227);
        button.FlatAppearance.BorderSize = 1;
        button.BackColor = active ? Color.FromArgb(39, 105, 190) : Color.White;
        button.ForeColor = active ? Color.White : Color.FromArgb(50, 68, 89);
        button.Font = new Font("Segoe UI Semibold", 9F, FontStyle.Bold);
        button.Cursor = active ? Cursors.Default : Cursors.Hand;
#endif
    }

    private void SetActivePageButtons()
    {
        alchemyPageButton.Enabled = showingProviderStatsPage;
        sub2ApiPageButton.Enabled = !showingProviderStatsPage;
        StylePageButton(alchemyPageButton, !showingProviderStatsPage);
        StylePageButton(sub2ApiPageButton, showingProviderStatsPage);
    }

    private void LayoutToolbarButtons(Panel toolbar)
    {
        int right = toolbar.ClientSize.Width - toolbar.Padding.Right;
        int top = Math.Max(toolbar.Padding.Top, (toolbar.ClientSize.Height - refreshButton.Height) / 2);

        int gap = Math.Max(6, toolbar.Padding.Left / 3);
#if TAKEOVER_V11
        alchemyPageButton.Location = new Point(toolbar.Padding.Left, top);
#else
        alchemyPageButton.Location = new Point(toolbar.Padding.Left,
            toolbar.ClientSize.Height - alchemyPageButton.Height - toolbar.Padding.Bottom);
#endif
        sub2ApiPageButton.Location = new Point(alchemyPageButton.Right + gap, alchemyPageButton.Top);

        startStackButton.Location = new Point(right - startStackButton.Width, top);
        right = startStackButton.Left - gap;
        refreshButton.Location = new Point(right - refreshButton.Width, top);
        right = refreshButton.Left - gap;
        startNodeAgentButton.Location = new Point(right - startNodeAgentButton.Width, top);
#if TAKEOVER_V11
        codexAccountButton.Location = new Point(startNodeAgentButton.Left - gap - codexAccountButton.Width, top);
#endif
    }

#if TAKEOVER_V11
    private void RefreshCodexAccountStatus()
    {
        DisplayCodexAccountStatus(takeover.ReadCodexAccountStatus(showingProviderStatsPage ? "pull" : "pool"));
    }

    private void DisplayCodexAccountStatus(CodexAccountStatus report)
    {
        string status = report.Status;
        bool ready = report.CanPoll;
        bool simulation = status == "simulation";
        bool retrying = status == "retrying";
        bool synchronizing = status == "waiting_heartbeat";
        codexAccountButton.Visible = !simulation;
        codexAccountButton.Text = codexLoginPending ? "Codex 登录中…" :
            ready && !retrying ? "Codex 已就绪" :
            status == "login_required" ? "登录节点 Codex" :
            status == "usage_unavailable" ? "Codex 使用受限" :
            status == "tool_unavailable" ? "节点 CLI 不可用" :
            retrying && ready ? "Codex 可接单" :
            retrying ? "正在重试…" : synchronizing ? "正在同步…" : "检查 Codex…";
        codexAccountButton.Enabled = !exiting && !codexLoginPending && status == "login_required";
        GlassTheme.ConfigureButton(codexAccountButton, ready && !retrying ? GlassButtonStyle.Ready : GlassButtonStyle.Secondary);

        bool pending = status == "checking" || retrying || synchronizing;
        if (!simulation)
        {
            string message = status == "login_required"
                ? "当前无法生图 · 节点 Codex 未登录，请点击「登录节点 Codex」。"
                : status == "usage_unavailable" ? "当前无法生图 · 节点 Codex 使用受限。"
                : status == "tool_unavailable" ? "当前无法生图 · 节点 Codex CLI 不可用。"
                : retrying && ready ? "核验正在重试 · 上次结果仍有效，可以接单。"
                : report.Connected == false ? "节点连接正在重试 · 暂停接新单。"
                : retrying ? "Codex 核验正在重试 · 暂停接新单，恢复后自动接单。"
                : synchronizing ? "Codex 核验已通过 · 正在同步接单状态。"
                : ready ? "节点 Codex 已就绪，可以接单。" : "接单状态待确认 · 正在核验节点 Codex。";
            string connection = report.Connected == true ? "已连接" : report.Connected == false ? "重试中" : "待确认";
            string account = report.Account == "signed_in" ? "已登录" : report.Account == "signed_out" ? "未登录" :
                ready ? "上次已登录" : "待确认";
            string quota = report.Quota == "available" ? "可用" : report.Quota == "restricted" ? "受限" :
                ready ? "上次可用" : "待确认";
            string phase = report.Stage == "initialize" ? "启动 Codex" : report.Stage == "account" ? "读取账号" :
                report.Stage == "quota" ? "读取额度" : report.Stage == "cli" ? "检查 CLI" : "";
            string failure = report.Error == "timeout" ? "超时" : report.Error == "transport" ? "连接异常" :
                report.Error == "unexpected_reply" ? "响应异常" :
                report.Error == "credential_changed" ? "状态有变化" : "";
            string last = report.LastSuccess.HasValue ? report.LastSuccess.Value.ToLocalTime().ToString("MM-dd HH:mm:ss") : "暂无";
            codexAccountNotice.Text = message + "\n连接 " + connection + " · 账号 " + account +
                " · 额度 " + quota + (phase.Length > 0 && failure.Length > 0 ? " · " + phase + failure : "") +
                " · 最近核验成功 " + last;
            codexAccountNotice.ForeColor = pending ? Color.FromArgb(116, 72, 8) :
                ready ? Color.FromArgb(24, 83, 65) : Color.FromArgb(135, 24, 38);
            codexAccountNotice.BackColor = pending ? Color.FromArgb(255, 243, 211) :
                ready ? Color.FromArgb(225, 245, 236) : Color.FromArgb(255, 223, 227);
        }
        codexAccountNotice.Visible = !simulation;

        string currentPage = showingProviderStatsPage ? ProviderStatsPageUrl : LocalStatusPageUrl;
        if (pageInitialized && webView.Source != null && webView.Source.AbsoluteUri == currentPage)
            webView.CoreWebView2.PostWebMessageAsString(ready || simulation ? "rb-codex-ready" : "rb-codex-blocked");
    }

    private async Task SignInToCodexAsync()
    {
        if (exiting || codexLoginPending) return;
        codexLoginPending = true;
        RefreshCodexAccountStatus();
        try
        {
            using (var process = takeover.StartCodexLogin())
            {
                pageStatus.Text = "请在浏览器完成 Codex 登录，检查通过后会自动恢复接单。";
                await Task.Run(() => process.WaitForExit());
                if (!exiting && process.ExitCode != 0)
                    pageStatus.Text = "Codex 登录未完成，可再次尝试。";
            }
        }
        catch (Exception)
        {
            if (!exiting) pageStatus.Text = "无法打开 Codex 登录，请检查配置的 CLI 是否可用。";
        }
        finally
        {
            codexLoginPending = false;
            if (!exiting) RefreshCodexAccountStatus();
        }
    }
#endif

    private void RefreshNodeButtonState()
    {
        if (exiting) return;
        SetNodeStartedState(IsLocalStatusPageListening());
    }

    private void SetNodeStartedState(bool started)
    {
        startNodeMenuItem.Text = started ? "Alchemy 节点已启动" : "启动 Alchemy 节点";
        startNodeMenuItem.Enabled = !started && !nodeStartPending;
#if TAKEOVER_V11
        if (showingProviderStatsPage)
        {
            startNodeAgentButton.Text = nodeStartPending ? "正在检查…" : "启动 404token";
            startNodeAgentButton.Enabled = !nodeStartPending && !exiting;
            StyleSecondaryButton(startNodeAgentButton);
            return;
        }
        startNodeAgentButton.Text = started ? "Alchemy 已启动" : "启动 Alchemy";
#else
        startNodeAgentButton.Text = started ? "已启动" : "启动 Alchemy 节点";
#endif
        startNodeAgentButton.Enabled = !started && !nodeStartPending;

        if (started || nodeStartPending)
        {
#if TAKEOVER_V11
            GlassTheme.ConfigureButton(startNodeAgentButton, started ? GlassButtonStyle.Ready : GlassButtonStyle.Secondary);
#else
            StyleSecondaryButton(startNodeAgentButton);
            startNodeAgentButton.BackColor = Color.FromArgb(229, 233, 239);
            startNodeAgentButton.ForeColor = Color.FromArgb(113, 123, 136);
            startNodeAgentButton.FlatAppearance.BorderColor = Color.FromArgb(215, 221, 229);
            startNodeAgentButton.Cursor = Cursors.Default;
#endif
            if (nodeStartPending)
            {
                startNodeAgentButton.Text = "正在启动…";
                startNodeMenuItem.Text = "正在启动 Alchemy 节点…";
            }
        }
        else
        {
            StylePrimaryButton(startNodeAgentButton);
        }
    }

    private async Task InitializeWebViewAsync()
    {
        if (pageInitialized || exiting) return;
        pageStatus.Text = "正在初始化网页内核…";
        try
        {
            string userDataDirectory = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "AlchemyRenderBridge", "WebView2");
#if TAKEOVER_V11
            if (takeover.Simulation) userDataDirectory = Path.Combine(deploymentDirectory, "webview-test-data");
#endif
            Directory.CreateDirectory(userDataDirectory);
            CoreWebView2Environment environment = await CoreWebView2Environment.CreateAsync(null, userDataDirectory);
            if (exiting) return;
            await webView.EnsureCoreWebView2Async(environment);
            if (exiting) return;
#if TAKEOVER_V11
            string cssPath = Path.Combine(deploymentDirectory, "dashboard.css");
            string scriptPath = Path.Combine(deploymentDirectory, "dashboard.js");
            if (File.Exists(cssPath) && File.Exists(scriptPath))
            {
                var serializer = new System.Web.Script.Serialization.JavaScriptSerializer();
                dashboardStyles = File.ReadAllText(cssPath);
                string wallpaper = Path.Combine(deploymentDirectory, "theme", "dashboard-lines.webp");
                if (File.Exists(wallpaper))
                    dashboardStyles += "\n:root[data-renderbridge] { --rb-wallpaper: url(\"data:image/webp;base64," +
                        Convert.ToBase64String(File.ReadAllBytes(wallpaper)) + "\"); }";
                string dashboard = "(" + File.ReadAllText(scriptPath) + ")(" +
                    serializer.Serialize(dashboardStyles) + "," + serializer.Serialize(LocalStatusPageUrl) + "," +
                    serializer.Serialize(ProviderStatsPageUrl) + ");";
                await webView.CoreWebView2.AddScriptToExecuteOnDocumentCreatedAsync(dashboard);
            }
            if (exiting) return;
#endif
            pageInitialized = true;
            pageStatus.Text = showingProviderStatsPage
                ? "正在连接 404token Provider 统计…"
                : "正在打开 Alchemy 状态页…";
#if TAKEOVER_V11
            if (showingProviderStatsPage)
                ShowProviderStatsPage();
            else
                OpenAlchemyStatusPage(IsLocalStatusPageListening());
#else
            if (showingProviderStatsPage)
                await EnsureProviderStatsViewerAsync();
            if (exiting) return;
            webView.Source = new Uri(showingProviderStatsPage ? ProviderStatsPageUrl : LocalStatusPageUrl);
#endif
        }
        catch (Exception)
        {
            if (!exiting)
                pageStatus.Text = "网页内核启动失败；请确认 WebView2 Runtime 已安装后重启 EXE。";
        }
    }

    private void WebView_NavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs e)
    {
#if TAKEOVER_V11
        if (exiting || showingStatusUnavailable || e.WebErrorStatus == CoreWebView2WebErrorStatus.OperationCanceled ||
            (e.IsSuccess && webView.CoreWebView2.Source == "about:blank")) return;
#endif
        if (showingProviderStatsPage && ViewingProviderBinding())
        {
            pageStatus.Text = "404token 节点绑定";
            return;
        }
        if (!e.IsSuccess)
        {
            pageStatus.Text = showingProviderStatsPage
                ? "404token Provider 统计页无法连接；请检查本机统计查看器和网络。"
                : "Alchemy 状态页无法连接；请确认本机 Alchemy Node Agent 正在运行。";
#if TAKEOVER_V11
            bool alchemyStopped = !showingProviderStatsPage && !IsLocalStatusPageListening();
            if (!showingProviderStatsPage)
                alchemyStatusListening = !alchemyStopped;
            ShowStatusUnavailable(alchemyStopped);
#endif
            return;
        }

#if TAKEOVER_V11
        RefreshCodexAccountStatus();
        if (showingProviderStatsPage && takeover.ProviderRoute.AutomaticProviderBinding)
        {
            pageStatus.Text = "404token 本机节点状态已加载。";
            return;
        }
#endif
        pageStatus.Text = showingProviderStatsPage
            ? "404token Provider 聚合统计页已加载；成功数按图片响应回执统计。"
            : "Alchemy 状态页已加载；统计来自本机 SharedPool Node Agent。";
    }

    private bool ViewingProviderBinding()
    {
        return webView.Source != null &&
            webView.Source.GetLeftPart(UriPartial.Path) == ProviderStatsPageUrl + "binding/";
    }

    private async void ShowAlchemyPage()
    {
        showingProviderStatsPage = false;
        SetActivePageButtons();
#if TAKEOVER_V11
        RefreshCodexAccountStatus();
        RefreshNodeButtonState();
#endif
        if (!pageInitialized)
        {
            await InitializeWebViewAsync();
            return;
        }
#if TAKEOVER_V11
        OpenAlchemyStatusPage(IsLocalStatusPageListening());
#else
        pageStatus.Text = "正在打开 Alchemy 状态页…";
        webView.CoreWebView2.Navigate(LocalStatusPageUrl);
#endif
    }

    private async void ShowProviderStatsPage()
    {
        showingProviderStatsPage = true;
        SetActivePageButtons();
#if TAKEOVER_V11
        RefreshCodexAccountStatus();
        RefreshNodeButtonState();
#endif
        if (!pageInitialized)
        {
            await InitializeWebViewAsync();
            return;
        }
        pageStatus.Text = "正在连接 404token Provider 统计…";
        bool listening = await EnsureProviderStatsViewerAsync();
        if (exiting || !showingProviderStatsPage) return;
        if (listening)
        {
#if TAKEOVER_V11
            showingStatusUnavailable = false;
#endif
            webView.CoreWebView2.Navigate(ProviderStatsPageUrl);
        }
        else
        {
            pageStatus.Text = "本机统计查看器未能启动；可点击刷新状态重试。";
#if TAKEOVER_V11
            ShowStatusUnavailable();
#endif
        }
    }

    private async void RefreshPage()
    {
        if (!pageInitialized)
        {
            await InitializeWebViewAsync();
            return;
        }
        if (!showingProviderStatsPage)
        {
            pageStatus.Text = "正在刷新 Alchemy 状态…";
#if TAKEOVER_V11
            bool listeningToAlchemy = IsLocalStatusPageListening();
            if (listeningToAlchemy && !showingStatusUnavailable && webView.Source != null && webView.Source.AbsoluteUri == LocalStatusPageUrl)
            {
                string refreshed = await webView.CoreWebView2.ExecuteScriptAsync(
                    "!!document.getElementById('refresh') && (document.getElementById('refresh').click(), true)");
                if (exiting || showingProviderStatsPage) return;
                if (refreshed == "true")
                {
                    pageStatus.Text = "已请求刷新 Alchemy 状态。";
                    return;
                }
            }
            OpenAlchemyStatusPage(listeningToAlchemy);
#else
            webView.CoreWebView2.Reload();
#endif
            return;
        }

        pageStatus.Text = "正在刷新 404token Provider 生图统计…";
        bool listening = await EnsureProviderStatsViewerAsync();
        if (exiting || !showingProviderStatsPage) return;
        if (!listening)
        {
            pageStatus.Text = "本机统计查看器未能启动；可点击刷新状态重试。";
#if TAKEOVER_V11
            ShowStatusUnavailable();
#endif
            return;
        }
        if (ViewingProviderBinding())
        {
            webView.CoreWebView2.Reload();
            return;
        }
        if (webView.Source != null && webView.Source.AbsoluteUri == ProviderStatsPageUrl)
        {
            string refreshed = await webView.CoreWebView2.ExecuteScriptAsync(
                "typeof window.renderBridgeRefreshProviderStats === 'function' && " +
                "(window.renderBridgeRefreshProviderStats(), true)");
            if (exiting || !showingProviderStatsPage) return;
            if (refreshed == "true")
            {
                pageStatus.Text = "已请求刷新 404token Provider 统计。";
                return;
            }
        }
#if TAKEOVER_V11
        showingStatusUnavailable = false;
#endif
        webView.CoreWebView2.Navigate(ProviderStatsPageUrl);
    }

#if TAKEOVER_V11
    private void OpenAlchemyStatusPage(bool listening)
    {
        alchemyStatusListening = listening;
        if (!listening)
        {
            ShowStatusUnavailable(true);
            return;
        }
        showingStatusUnavailable = false;
        pageStatus.Text = "正在打开 Alchemy 状态页…";
        webView.CoreWebView2.Navigate(LocalStatusPageUrl);
    }

    private void ShowStatusUnavailable(bool alchemyStopped = false)
    {
        bool automaticProvider = showingProviderStatsPage && takeover.ProviderRoute.AutomaticProviderBinding;
        string title = automaticProvider ? "404token 节点" : showingProviderStatsPage ? "Sub2API 生图服务统计" : "Alchemy 节点";
        string heading = automaticProvider ? "正在准备 404token 节点" : alchemyStopped ? "正在连接 Alchemy" : "状态暂不可用";
        string details = automaticProvider
            ? "完成 Alchemy 账号绑定后，RenderBridge 会自动向 404token 服务登记并连接。"
            : showingProviderStatsPage
            ? "暂时无法读取 404token 统计。点击工具栏中的「刷新状态」重试。"
            : alchemyStopped
                ? "Worker 就绪后会自动打开状态页。连接中断时，管理器会继续重试。"
                : "暂时无法读取 Alchemy 节点状态。点击工具栏中的「刷新状态」重试。";
        if (alchemyStopped && !nodeStartPending)
            pageStatus.Text = heading;
        showingStatusUnavailable = true;
        webView.CoreWebView2.NavigateToString(
            "<!doctype html><html lang=\"zh-CN\" data-renderbridge=\"unavailable\"><head>" +
            "<meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">" +
            "<title>" + title + "</title><style>" + dashboardStyles + "</style></head><body>" +
            "<header><h1>" + title + "</h1></header><section class=\"card\"><h2>" + heading + "</h2>" +
            "<p class=\"muted\">" + details + "</p></section></body></html>");
    }
#endif

    private bool IsProviderStatsViewerListening()
    {
        try
        {
            using (TcpClient client = new TcpClient())
            {
                client.Connect("127.0.0.1", new Uri(ProviderStatsPageUrl).Port);
                return true;
            }
        }
        catch
        {
            return false;
        }
    }

    private async Task<bool> EnsureProviderStatsViewerAsync()
    {
        if (exiting) return false;
#if TAKEOVER_V11
        if (takeover.ProviderRoute.AutomaticProviderBinding)
            return IsProviderStatsViewerListening() && (await takeover.ReadStatusAsync(takeover.ProviderRoute)).StatusReceived;
#endif
        if (IsProviderStatsViewerListening()) return true;
#if TAKEOVER_V11
        try
        {
            if (takeover.StartProviderViewer() == null) return false;
        }
        catch
        {
            return false;
        }
#else
        if (!File.Exists(providerStatsStartupScript)) return false;

        ProcessStartInfo info = new ProcessStartInfo();
        info.FileName = PowerShellPath();
        using (Process owner = Process.GetCurrentProcess())
            info.Arguments = "-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"" +
                providerStatsStartupScript + "\" -OwnerProcessId " + owner.Id;
        info.WorkingDirectory = deploymentDirectory;
        info.UseShellExecute = false;
        info.CreateNoWindow = true;
        try
        {
            Process process = Process.Start(info);
            if (process != null) process.Dispose();
        }
        catch
        {
            return false;
        }
#endif

        for (int attempt = 0; attempt < 24; attempt++)
        {
            if (exiting) return false;
            if (IsProviderStatsViewerListening()) return true;
            await Task.Delay(250);
        }
        return IsProviderStatsViewerListening();
    }

    private string PowerShellPath()
    {
        return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),
            @"WindowsPowerShell\v1.0\powershell.exe");
    }

    private void StartStackButton_Click(object sender, EventArgs e)
    {
        if (!File.Exists(stackStartupScript))
        {
            MessageBox.Show(this, "没有找到启动脚本：\r\n" + stackStartupScript,
                "无法启动", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return;
        }

        startStackButton.Enabled = false;
        pageStatus.Text = "正在提交本地 Bridge 服务启动请求…";
        BackgroundWorker worker = new BackgroundWorker();
        worker.DoWork += delegate(object sender2, DoWorkEventArgs args)
        {
            ProcessStartInfo info = new ProcessStartInfo();
            info.FileName = PowerShellPath();
            info.Arguments = "-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"" + stackStartupScript + "\"";
            info.WorkingDirectory = deploymentDirectory;
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            info.RedirectStandardOutput = true;
            info.RedirectStandardError = true;
            using (Process process = new Process())
            {
                process.StartInfo = info;
                process.Start();
                string output = process.StandardOutput.ReadToEnd();
                string error = process.StandardError.ReadToEnd();
                process.WaitForExit();
                args.Result = new StartResult(process.ExitCode, output, error);
            }
        };
        worker.RunWorkerCompleted += delegate(object sender2, RunWorkerCompletedEventArgs args)
        {
            startStackButton.Enabled = true;
            if (args.Error != null)
            {
                pageStatus.Text = "本地 Bridge 服务启动请求失败。";
                MessageBox.Show(this, args.Error.Message, "启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return;
            }

            StartResult result = (StartResult)args.Result;
            if (result.ExitCode == 0)
            {
                pageStatus.Text = "本地 Bridge 服务启动请求已提交；状态数据仍由 Node Agent 提供。";
                trayIcon.ShowBalloonTip(2500, "Render Bridge", "启动请求已提交。", ToolTipIcon.Info);
                RefreshPage();
            }
            else
            {
                string detail = String.IsNullOrWhiteSpace(result.Error) ? result.Output : result.Error;
                if (String.IsNullOrWhiteSpace(detail)) detail = "退出代码：" + result.ExitCode;
                pageStatus.Text = "本地 Bridge 服务启动请求失败。";
                MessageBox.Show(this, detail.Trim(), "启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        };
        worker.RunWorkerAsync();
    }

    private async void StartNodeAgentButton_Click(object sender, EventArgs e)
    {
#if TAKEOVER_V11
        await StartManagedWorkersAsync("pool");
#else
        if (IsLocalStatusPageListening())
        {
            SetNodeStartedState(true);
            pageStatus.Text = "Alchemy 节点已运行，正在刷新状态…";
            ShowAlchemyPage();
            return;
        }

        if (!File.Exists(nodeAgentStartupScript))
        {
            MessageBox.Show(this, "没有找到本机节点启动脚本：\r\n" + nodeAgentStartupScript,
                "无法启动本机节点", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return;
        }

        if (nodeAgentProcess == null || nodeAgentProcess.HasExited)
        {
            ProcessStartInfo info = new ProcessStartInfo();
            info.FileName = PowerShellPath();
            info.Arguments = "-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"" + nodeAgentStartupScript + "\"";
            info.WorkingDirectory = Path.GetDirectoryName(nodeAgentStartupScript);
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            try
            {
                nodeAgentProcess = Process.Start(info);
            }
            catch (Exception exception)
            {
                pageStatus.Text = "Alchemy 节点启动失败。";
                MessageBox.Show(this, exception.Message, "无法启动 Alchemy 节点",
                    MessageBoxButtons.OK, MessageBoxIcon.Error);
                return;
            }
        }

        nodeStartPending = true;
        SetNodeStartedState(false);
        pageStatus.Text = "正在启动 Alchemy SharedPool Node Agent…";
        bool ready = await WaitForLocalStatusPageAsync(nodeAgentProcess);
        nodeStartPending = false;
        SetNodeStartedState(ready || IsLocalStatusPageListening());

        if (ready)
        {
            pageStatus.Text = "Alchemy 节点已启动，正在载入实时统计…";
            ShowAlchemyPage();
            trayIcon.ShowBalloonTip(2500, "RenderBridge", "本机节点已启动。", ToolTipIcon.Info);
            return;
        }

        if (nodeAgentProcess == null || nodeAgentProcess.HasExited)
        {
            int exitCode = nodeAgentProcess == null ? -1 : nodeAgentProcess.ExitCode;
            pageStatus.Text = "Alchemy 节点未能启动；请检查 SharedPool Agent 安装和 Python 3.12 环境。";
            MessageBox.Show(this,
                "Alchemy 节点启动脚本已退出（代码 " + exitCode + "）。请确认 SharedPool Node Agent、已登记节点状态和 Python 3.12 环境可用。",
                "Alchemy 节点启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
        else
        {
            pageStatus.Text = "Alchemy 节点进程仍在启动，但状态页尚未就绪；可稍后刷新或再次检查。";
        }
#endif
    }

#if TAKEOVER_V11
    private async Task StartManagedWorkersAsync(string kind, bool automatic = false)
    {
        if (exiting || nodeStartPending) return;
        nodeStartPending = true;
        startStackButton.Enabled = false;
        SetNodeStartedState(false);
        try
        {
            if (kind == null)
            {
                if (!automatic || nextWorkerCheck == DateTime.MaxValue)
                    pageStatus.Text = "正在连接 Alchemy 和 404token…";
                var results = await Task.WhenAll(takeover.StartAsync(0), takeover.StartAsync(1));
                if (!exiting && (!automatic || !Array.TrueForAll(results, result => result == "Worker 已运行")))
                    pageStatus.Text = takeover.Routes[0].Name + " · " + results[0] + "     " + takeover.Routes[1].Name + " · " + results[1];
            }
            else
            {
                int index = Array.FindIndex(takeover.Routes, route => route.Kind == kind);
                string name = takeover.Routes[index].Name;
                pageStatus.Text = "正在检查 " + name + "…";
                string result = await takeover.StartAsync(index);
                if (!exiting) pageStatus.Text = name + " · " + result;
            }
        }
        finally
        {
            nodeStartPending = false;
            nextWorkerCheck = DateTime.UtcNow.AddSeconds(6);
            if (!exiting && !IsDisposed)
            {
                startStackButton.Enabled = true;
                RefreshNodeButtonState();
                if (pageInitialized && !showingProviderStatsPage && alchemyStatusListening != true && IsLocalStatusPageListening())
                    OpenAlchemyStatusPage(true);
            }
        }
    }
#endif

    private bool IsLocalStatusPageListening()
    {
        try
        {
            using (TcpClient client = new TcpClient())
            {
                client.Connect("127.0.0.1", alchemyStatusPort);
                return true;
            }
        }
        catch
        {
            return false;
        }
    }

    private async Task<bool> WaitForLocalStatusPageAsync(Process process)
    {
        for (int attempt = 0; attempt < 45; attempt++)
        {
            if (IsLocalStatusPageListening()) return true;
            if (process == null || process.HasExited) return false;
            await Task.Delay(1000);
        }
        return IsLocalStatusPageListening();
    }

    private void MainForm_FormClosing(object sender, FormClosingEventArgs e)
    {
#if TAKEOVER_V11
        if (exitAllowed) return;
        if (e.CloseReason == CloseReason.WindowsShutDown)
        {
            takeover.RequestStop();
            return;
        }
        e.Cancel = true;
        if (exiting) return;
        if (e.CloseReason != CloseReason.UserClosing)
        {
            BeginInvoke((Action)ExitApplication);
            return;
        }
        Hide();
        if (!takeover.Simulation)
            trayIcon.ShowBalloonTip(1800, "RenderBridge", "已收进托盘，Worker 继续运行。需要停止时从托盘菜单退出。", ToolTipIcon.Info);
#else
        if (exiting) return;
        e.Cancel = true;
        Hide();
        trayIcon.ShowBalloonTip(1800, "Render Bridge", "程序已缩小到系统托盘。右键图标可退出 RenderBridge。", ToolTipIcon.Info);
#endif
    }

    private void ShowWindow()
    {
        Show();
        WindowState = FormWindowState.Normal;
        Activate();
    }

#if TAKEOVER_V11
    private async void ExitApplication()
#else
    private void ExitApplication()
#endif
    {
        if (exiting) return;
        exiting = true;
#if TAKEOVER_V11
        startStackButton.Enabled = false;
        startNodeAgentButton.Enabled = false;
        startNodeMenuItem.Enabled = false;
        try
        {
            var shutdown = takeover.StopOwnedAsync();
            if (!shutdown.IsCompleted)
            {
                ShowWindow();
                pageStatus.Text = "正在退出，等待本次启动的 Worker 收尾…";
            }
            await shutdown;
        }
        catch (Exception)
        {
            exiting = false;
            startStackButton.Enabled = true;
            RefreshNodeButtonState();
            pageStatus.Text = "暂未确认 Worker 已退出，可从托盘再次退出。";
            return;
        }
        exitAllowed = true;
#endif
        nodeStatusTimer.Stop();
        trayIcon.Visible = false;
        trayIcon.Dispose();
        Close();
    }

    private static string ExitEventName()
    {
        using (var sha = SHA256.Create())
        {
            string path = Path.GetFullPath(AppDomain.CurrentDomain.BaseDirectory).TrimEnd('\\').ToUpperInvariant();
            string suffix = BitConverter.ToString(sha.ComputeHash(Encoding.Unicode.GetBytes(path))).Replace("-", "");
            return InstanceName + ".Exit." + suffix;
        }
    }

    [STAThread]
    private static void Main(string[] args)
    {
        if (args.Length == 1 && args[0] == "--exit")
        {
            try
            {
                using (var exitRequest = EventWaitHandle.OpenExisting(ExitEventName()))
                    Environment.ExitCode = exitRequest.Set() ? 0 : 1;
            }
            catch (WaitHandleCannotBeOpenedException) { Environment.ExitCode = 2; }
            return;
        }
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        try
        {
#if TAKEOVER_V11
            if (!File.Exists(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "takeover.json")))
            {
                bool setupOwner;
                using (var setupLock = new Mutex(true, InstanceName + ".FirstRun", out setupOwner))
                {
                    if (!setupOwner)
                    {
                        MessageBox.Show("首次运行引导已经打开，请在引导窗口中继续。", "RenderBridge", MessageBoxButtons.OK, MessageBoxIcon.Information);
                        return;
                    }
                    string setup = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "FirstRunSetup.ps1");
                    if (!File.Exists(setup))
                        throw new FileNotFoundException("缺少首次运行引导程序，请重新解压完整安装包。", setup);
                    var info = new ProcessStartInfo {
                        FileName = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),
                            @"WindowsPowerShell\v1.0\powershell.exe"),
                        Arguments = "-NoProfile -ExecutionPolicy Bypass -STA -File \"" + setup + "\"",
                        WorkingDirectory = AppDomain.CurrentDomain.BaseDirectory,
                        UseShellExecute = false, CreateNoWindow = true
                    };
                    using (var wizard = Process.Start(info))
                    {
                        if (wizard == null) throw new InvalidOperationException("无法启动首次运行引导程序。");
                        wizard.WaitForExit();
                        if (wizard.ExitCode != 0 || !File.Exists(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "takeover.json")))
                            return;
                    }
                }
            }
#endif
            using (EventWaitHandle showRequest = new EventWaitHandle(false, EventResetMode.AutoReset, InstanceName + ".Show"))
            {
                bool firstInstance;
                using (Mutex instance = new Mutex(true, InstanceName, out firstInstance))
                {
                    if (!firstInstance)
                    {
                        showRequest.Set();
                        return;
                    }

                    using (var exitRequest = new EventWaitHandle(false, EventResetMode.AutoReset, ExitEventName()))
                    using (RenderBridgeLauncher form = new RenderBridgeLauncher())
                    {
                        // Create the handle before another launch can request activation.
                        IntPtr handle = form.Handle;
                        RegisteredWaitHandle activation = ThreadPool.RegisterWaitForSingleObject(
                            showRequest, delegate
                            {
                                try
                                {
                                    form.BeginInvoke((Action)delegate { if (!form.exiting) form.ShowWindow(); });
                                }
                                catch (InvalidOperationException) { } // The form is closing.
                            }, null, Timeout.Infinite, false);
                        RegisteredWaitHandle requestExit = ThreadPool.RegisterWaitForSingleObject(
                            exitRequest, delegate
                            {
                                try { form.BeginInvoke((Action)form.ExitApplication); }
                                catch (InvalidOperationException) { }
                            }, null, Timeout.Infinite, false);
                        try { Application.Run(form); }
                        finally { requestExit.Unregister(null); activation.Unregister(null); }
                    }
                }
            }
        }
        catch (Exception exception)
        {
            MessageBox.Show(exception.ToString(), "Render Bridge 控制台启动失败",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }

    private sealed class StartResult
    {
        public readonly int ExitCode;
        public readonly string Output;
        public readonly string Error;

        public StartResult(int exitCode, string output, string error)
        {
            ExitCode = exitCode;
            Output = output;
            Error = error;
        }
    }
}
