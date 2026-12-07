using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Management;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

internal sealed class TakeoverProfile
{
    public int Version { get; set; }
    public string Mode { get; set; }
    public string CodexHome { get; set; }
    public RouteProfile[] Routes { get; set; }
    public int ProviderViewerPort { get; set; }

    internal static TakeoverProfile Read(string path)
    {
        var profile = new JavaScriptSerializer().Deserialize<TakeoverProfile>(File.ReadAllText(path));
        if (profile == null || profile.Version != 1 || (profile.Mode != "existing" && profile.Mode != "simulation") ||
            profile.Routes == null || profile.Routes.Length != 2 || profile.Routes.Any(route => route == null) ||
            profile.Routes.Count(route => route.Kind == "pool") != 1 || profile.Routes.Count(route => route.Kind == "pull") != 1)
            throw new InvalidDataException("接管配置格式无效。");

        bool simulation = profile.Mode == "simulation";
        if (profile.ProviderViewerPort != 0 && (!simulation || profile.ProviderViewerPort < 1024 || profile.ProviderViewerPort > 65535))
            throw new InvalidDataException("统计页端口配置无效。");
        if (!simulation) RequireFullPath(profile.CodexHome);
        foreach (var route in profile.Routes) route.Validate(simulation);
        if (String.Equals(Path.GetFullPath(profile.Routes[0].StateDir).TrimEnd('\\'),
                          Path.GetFullPath(profile.Routes[1].StateDir).TrimEnd('\\'), StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("两条线路必须使用各自的状态目录。");
        if (profile.Routes.Any(route => route.AutomaticProviderBinding) &&
            new Uri(profile.Routes[0].StatusUrl).Port == new Uri(profile.Routes[1].StatusUrl).Port)
            throw new InvalidDataException("两条线路必须使用不同的本机状态端口。");
        return profile;
    }

    internal static void RequireFullPath(string path)
    {
        if (String.IsNullOrWhiteSpace(path) || path.IndexOfAny(new[] { '"', '\r', '\n' }) >= 0 ||
            !Path.IsPathRooted(path) || Path.GetPathRoot(path).Length < 3)
            throw new InvalidDataException("接管配置包含无效的本机路径。");
    }
}

internal sealed class RouteProfile
{
    public string Kind { get; set; }
    public string Python { get; set; }
    public string SourceDir { get; set; }
    public string StateDir { get; set; }
    public string AgentConfig { get; set; }
    public string StatusUrl { get; set; }
    public string BridgeUrl { get; set; }
    public string NodeTokenFile { get; set; }
    public string NodeAccessKeyFile { get; set; }
    public string StatsTokenFile { get; set; }
    public string BindingId { get; set; }
    public double IntervalSeconds { get; set; }
    public bool FastUploadRetry { get; set; }
    public bool AutomaticProviderBinding { get; set; }

    internal string Name { get { return Kind == "pool" ? "Alchemy RenderBridge" : "404token Sub2API"; } }
    internal bool SharedWorker { get { return Kind == "pool" || AutomaticProviderBinding; } }
    internal string Module { get { return "render_bridge.agent." + (SharedWorker ? "pool_node" : "hatchet_sidecar"); } }
    internal string Command { get { return SharedWorker ? "run" : "pull-worker"; } }

    internal void Validate(bool simulation)
    {
        foreach (var path in new[] { Python, SourceDir, StateDir, AgentConfig }) TakeoverProfile.RequireFullPath(path);
        if (Double.IsNaN(IntervalSeconds) || IntervalSeconds < 0.2 || IntervalSeconds > 60)
            throw new InvalidDataException("轮询间隔无效。");

        var status = Endpoint(StatusUrl);
        if (AutomaticProviderBinding)
        {
            var provider = Endpoint(BridgeUrl);
            if (Kind != "pull" || simulation || provider.Scheme != "https" ||
                (provider.AbsolutePath != "/" && provider.AbsolutePath != "/renderbridge-pool") ||
                !String.IsNullOrEmpty(NodeTokenFile) || !String.IsNullOrEmpty(NodeAccessKeyFile) ||
                !String.IsNullOrEmpty(StatsTokenFile))
                throw new InvalidDataException("404token 自动绑定需要独立的 HTTPS 节点池配置。");
        }
        if (SharedWorker)
        {
            if (status.Host != "127.0.0.1" || status.Scheme != "http" || status.AbsolutePath != "/api/status")
                throw new InvalidDataException("共享节点的状态地址必须是本机状态 API。");
            if (simulation) RequireLoopbackEnrollment(Path.Combine(StateDir, "shared-node.json"));
            return;
        }

        TakeoverProfile.RequireFullPath(NodeTokenFile);
        TakeoverProfile.RequireFullPath(StatsTokenFile);
        if (!String.IsNullOrEmpty(NodeAccessKeyFile))
        {
            TakeoverProfile.RequireFullPath(NodeAccessKeyFile);
            if (new[] { NodeTokenFile, StatsTokenFile }.Any(path =>
                String.Equals(Path.GetFullPath(path), Path.GetFullPath(NodeAccessKeyFile), StringComparison.OrdinalIgnoreCase)))
                throw new InvalidDataException("设备凭据需使用独立文件。");
        }
        if (String.Equals(Path.GetFullPath(NodeTokenFile), Path.GetFullPath(StatsTokenFile), StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("Worker 和只读统计需要各自的凭据。");
        var bridge = Endpoint(BridgeUrl);
        if (String.IsNullOrWhiteSpace(BindingId) ||
            (simulation ? (bridge.Scheme != "http" || bridge.Host != "127.0.0.1") : bridge.Scheme != "https") ||
            StatusUrl != BridgeUrl.TrimEnd('/') + "/bridge/v1/provider-stats")
            throw new InvalidDataException("404token 的状态地址与绑定不匹配。");
    }

    private static Uri Endpoint(string value)
    {
        Uri uri;
        if (!Uri.TryCreate(value, UriKind.Absolute, out uri) || uri.UserInfo.Length != 0 || uri.Query.Length != 0 || uri.Fragment.Length != 0)
            throw new InvalidDataException("接管端点地址无效。");
        return uri;
    }

    internal static void RequireLoopbackEnrollment(string path)
    {
        var enrollment = ReadJson(path);
        var url = Endpoint(TakeoverRuntime.StringValue(enrollment, "url"));
        var profiles = enrollment.ContainsKey("profiles") ? enrollment["profiles"] as IList : null;
        if (url.Scheme != "http" || url.Host != "127.0.0.1" || profiles == null ||
            profiles.Count != 1 || !Object.Equals(profiles[0], "fake-image"))
            throw new InvalidDataException("模拟绑定只允许本机 FakeRenderer。");
    }

    internal static Dictionary<string, object> ReadJson(string path)
    {
        return new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(path));
    }
}

internal sealed class RouteStatus
{
    internal string Name;
    internal int Workers;
    internal string Availability = "状态暂不可读";
    internal string Phase;
    internal string Metrics;
    internal string Account;
    internal string Error;
    internal bool StatusReceived;
}

internal sealed class CodexAccountStatus
{
    internal string Status = "checking";
    internal bool CanPoll;
    internal bool? Connected;
    internal string Account;
    internal string Quota;
    internal string Stage;
    internal string Error;
    internal DateTimeOffset? LastSuccess;
}

internal sealed class TakeoverRuntime : IDisposable
{
    private readonly TakeoverProfile profile;
    private readonly HttpClient http;
    private readonly SemaphoreSlim[] startLocks = { new SemaphoreSlim(1), new SemaphoreSlim(1) };
    private readonly object lifetimeLock = new object();
    private readonly List<ManagedWorker> owned = new List<ManagedWorker>();
    private readonly WorkerJob job = new WorkerJob();
    private readonly string codexProbeSession = Guid.NewGuid().ToString("N");
    private bool shutdownRequested;

    internal TakeoverRuntime(TakeoverProfile profile)
    {
        this.profile = profile;
        System.Net.ServicePointManager.SecurityProtocol = System.Net.SecurityProtocolType.Tls12;
        http = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false }) {
            Timeout = TimeSpan.FromSeconds(10), MaxResponseContentBufferSize = 256 * 1024
        };
    }

    internal RouteProfile[] Routes { get { return profile.Routes; } }
    internal bool Simulation { get { return profile.Mode == "simulation"; } }
    internal int ProviderViewerPort { get { return profile.ProviderViewerPort == 0 ? 8767 : profile.ProviderViewerPort; } }
    internal RouteProfile ProviderRoute { get { return profile.Routes.Single(route => route.Kind == "pull"); } }

    internal CodexAccountStatus ReadCodexAccountStatus(string kind)
    {
        if (Simulation) return new CodexAccountStatus { Status = "simulation", CanPoll = true };
        int owner;
        using (var process = Process.GetCurrentProcess()) owner = process.Id;
        var file = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "codex-account-" + kind + ".json");
        try
        {
            var data = RouteProfile.ReadJson(file);
            if (!Object.Equals(Count(data, "owner"), owner) || StringValue(data, "session") != codexProbeSession)
                return new CodexAccountStatus();
            object connected, canPoll;
            data.TryGetValue("connected", out connected);
            data.TryGetValue("can_poll", out canPoll);
            DateTimeOffset? heartbeat = ReadUnixDate(data, "heartbeat_at");
            bool fresh = heartbeat.HasValue && Math.Abs((DateTimeOffset.UtcNow - heartbeat.Value).TotalSeconds) <= 75;
            return new CodexAccountStatus {
                Status = fresh ? StringValue(data, "status") : "checking",
                CanPoll = fresh && Object.Equals(canPoll, true),
                Connected = fresh ? connected as bool? : null,
                Account = StringValue(data, "account"),
                Quota = StringValue(data, "quota"),
                Stage = StringValue(data, "stage"),
                Error = StringValue(data, "error"),
                LastSuccess = ReadUnixDate(data, "last_success_at")
            };
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        catch (ArgumentException) { }
        catch (InvalidOperationException) { }
        return new CodexAccountStatus();
    }

    private static DateTimeOffset? ReadUnixDate(Dictionary<string, object> data, string key)
    {
        object value;
        long seconds;
        if (data.TryGetValue(key, out value) &&
            Int64.TryParse(Convert.ToString(value, CultureInfo.InvariantCulture), out seconds) &&
            seconds >= 0 && seconds < 253402300800L)
            return DateTimeOffset.FromUnixTimeSeconds(seconds);
        return null;
    }

    internal Process StartCodexLogin()
    {
        if (Simulation) throw new InvalidOperationException();
        var config = RouteProfile.ReadJson(profile.Routes.Single(route => route.Kind == "pool").AgentConfig);
        var executable = StringValue(Section(config, "codex"), "executable");
        TakeoverProfile.RequireFullPath(executable);
        if (!File.Exists(executable)) throw new FileNotFoundException();
        var info = new ProcessStartInfo(executable, "login") {
            UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = profile.CodexHome
        };
        info.EnvironmentVariables["CODEX_HOME"] = profile.CodexHome;
        return Process.Start(info);
    }

    internal async Task<RouteStatus> ReadStatusAsync(RouteProfile route)
    {
        var result = new RouteStatus { Name = route.Name, Workers = -1 };
        try { result.Workers = await Task.Run(() => WorkerRoots(route)); }
        catch (Exception e) { result.Error = e.GetType().Name; }
        try
        {
            var data = await ReadRemoteAsync(route);
            if (route.SharedWorker)
            {
                var node = Section(data, "node");
                result.Availability = StringValue(node, "availability");
                result.Phase = StringValue(Section(data, "current_execution"), "state");
                var metrics = Section(data, "metrics");
                result.Metrics = String.Format("已确认 {0}  ·  执行中 {1}  ·  待确认 {2}",
                    Count(metrics, "ack_accepted"), Count(metrics, "in_progress"), Count(metrics, "ack_pending"));
                result.Account = StringValue(Section(data, "codex_health"), "account");
            }
            else
            {
                var service = Section(data, "service");
                result.Availability = StringValue(service, "worker");
                result.Phase = StringValue(service, "codex_slot");
                var metrics = Section(data, "metrics");
                result.Metrics = String.Format("排队 {0}  ·  执行中 {1}  ·  待回传 {2}  ·  已确认 {3}",
                    Count(metrics, "queued"), Count(metrics, "in_progress"), Count(metrics, "waiting_delivery"), Count(metrics, "returned_to_sub2api"));
                result.Account = StringValue(Section(service, "codex_health"), "account");
            }
            result.StatusReceived = true;
        }
        catch (Exception e) { result.Error = e.GetType().Name; }
        return result;
    }

    internal async Task<string> StartAsync(int index)
    {
        var route = profile.Routes[index];
        var gate = startLocks[index];
        await gate.WaitAsync();
        try
        {
            lock (lifetimeLock)
            {
                if (shutdownRequested) return "管理器正在退出";
                if (owned.Any(w => w.Kind == route.Kind && !w.Process.HasExited)) return "Worker 已运行";
            }
            int workers = await Task.Run(() => WorkerRoots(route));
            if (workers > 1) return "发现重复 Worker，请核对进程";
            if (workers == 1) return "已接管运行状态";

            ValidateLaunchInputs(route);
            if (route.SharedWorker && IsPortListening(new Uri(route.StatusUrl).Port))
                return "本机状态端口已占用，请核对节点";
            if (!route.SharedWorker)
            {
                var status = await ReadRemoteAsync(route);
                var service = Section(status, "service");
                var worker = StringValue(service, "worker");
                object pullFresh;
                var metrics = Section(status, "metrics");
                bool stopped = worker == "attention" && service.TryGetValue("pull_fresh", out pullFresh) &&
                    Object.Equals(pullFresh, false) && Object.Equals(Count(metrics, "in_progress"), 0);
                if (worker != "offline" && worker != "unknown" && !stopped)
                    return "等待上一次 Worker 连接释放";
            }

            // Repeat identification after network preflight; the legacy launcher may have started meanwhile.
            workers = await Task.Run(() => WorkerRoots(route));
            if (workers != 0) return workers == 1 ? "已接管运行状态" : "发现重复 Worker，请核对进程";

            var process = LaunchOwned(route.Kind, name => BuildStartInfo(route, name));
            if (process == null) return "管理器正在退出";
            for (int attempt = 0; attempt < 6; attempt++)
            {
                await Task.Delay(TimeSpan.FromSeconds(1));
                lock (lifetimeLock) { if (shutdownRequested) return "管理器正在退出"; }
                if (process.HasExited) return "Worker 启动后退出，代码 " + process.ExitCode;
                var status = await ReadStatusAsync(route);
                if (status.StatusReceived && status.Workers == 1 &&
                    (status.Availability == "available" || status.Availability == "busy"))
                    return "已连接";
            }
            return route.AutomaticProviderBinding && !File.Exists(Path.Combine(route.StateDir, "shared-node.json"))
                ? "等待 Alchemy 绑定，404token 将自动登记"
                : "进程已启动，等待状态同步";
        }
        catch (InvalidDataException e) { return e.Message; }
        catch (Exception) { return "启动检查失败，请核对本机绑定和网络"; }
        finally { gate.Release(); }
    }

    private void ValidateLaunchInputs(RouteProfile route)
    {
        if (!File.Exists(route.Python) || !Directory.Exists(route.SourceDir) || !Directory.Exists(route.StateDir) || !File.Exists(route.AgentConfig))
            throw new InvalidDataException("原有运行时、状态目录或配置缺失。");
        var config = RouteProfile.ReadJson(route.AgentConfig);
        if (config.ContainsKey("codex_channel"))
            throw new InvalidDataException("当前运行配置启用了跨线路队列，请核对后再启动。");
        if (Simulation)
        {
            var profiles = config.ContainsKey("enabled_profiles") ? config["enabled_profiles"] as IList : null;
            if (profiles == null || profiles.Count != 1 || !Object.Equals(profiles[0], "fake-image"))
                throw new InvalidDataException("模拟只允许 FakeRenderer。");
        }
        else if (!Directory.Exists(profile.CodexHome))
            throw new InvalidDataException("本机 Codex 会话目录不可用。");

        if (route.Kind == "pool" && !File.Exists(Path.Combine(route.StateDir, "shared-node.json")))
            throw new InvalidDataException("现有 Alchemy 节点绑定缺失。");
        if (route.Kind == "pool" && Simulation)
            RouteProfile.RequireLoopbackEnrollment(Path.Combine(route.StateDir, "shared-node.json"));
    }

    internal Process StartProviderViewer()
    {
        if (ProviderRoute.AutomaticProviderBinding) return null;
        return LaunchOwned("viewer", name =>
        {
            var folder = AppDomain.CurrentDomain.BaseDirectory;
            var route = profile.Routes.Single(r => r.Kind == "pull");
            var alchemy = profile.Routes.Single(r => r.Kind == "pool");
            var start = BuildManagedStartInfo(route.Python, folder, name, "--viewer " +
                Quote(Path.Combine(folder, "provider_stats.py")) + " --config " +
                Quote(Path.Combine(folder, "provider-stats.json")) + " --port " + ProviderViewerPort +
                " --alchemy-state " + Quote(alchemy.StateDir) + " --binding-state " +
                Quote(Path.Combine(route.StateDir, "provider-pool-binding")) +
                (Simulation ? " --binding-simulation" : ""));
            start.EnvironmentVariables["PYTHONPATH"] = route.SourceDir;
            return start;
        });
    }

    private Process LaunchOwned(string kind, Func<string, ProcessStartInfo> startInfo)
    {
        lock (lifetimeLock)
        {
            if (shutdownRequested) return null;
            var running = owned.FirstOrDefault(w => w.Kind == kind && !w.Process.HasExited);
            if (running != null) return running.Process;
            foreach (var exited in owned.Where(w => w.Kind == kind).ToArray())
            {
                owned.Remove(exited);
                exited.Stop.Dispose();
                exited.Process.Dispose();
            }
            string name = @"Local\RenderBridge.WorkerStop." + Guid.NewGuid().ToString("N");
            var stop = new EventWaitHandle(false, EventResetMode.ManualReset, name);
            try
            {
                var info = startInfo(name);
                info.RedirectStandardError = Simulation;
                var process = Process.Start(info);
                if (process == null) throw new InvalidOperationException("Worker process did not start.");
                if (Simulation)
                {
                    process.ErrorDataReceived += (sender, args) =>
                    {
                        if (args.Data != null) Console.Error.WriteLine(kind + ": " + args.Data);
                    };
                    process.BeginErrorReadLine();
                }
                owned.Add(new ManagedWorker { Kind = kind, Process = process, Stop = stop });
                return process;
            }
            catch { stop.Dispose(); throw; }
        }
    }

    private ProcessStartInfo BuildStartInfo(RouteProfile route, string stopEvent)
    {
        string command = route.SharedWorker ? route.Command : "--url " + Quote(route.BridgeUrl) + " " + route.Command;
        if (route.AutomaticProviderBinding)
        {
            var parent = profile.Routes.Single(item => item.Kind == "pool");
            command = "--automatic-provider-binding " + Quote(route.BridgeUrl) + " " + Quote(parent.StateDir) +
                " " + command + " --url " + Quote(route.BridgeUrl);
        }
        var info = BuildManagedStartInfo(route.Python, route.SourceDir, stopEvent, "-m " + route.Module + " " + command +
            " --state-dir " + Quote(route.StateDir) + " --config " + Quote(route.AgentConfig) +
            " --interval " + route.IntervalSeconds.ToString(CultureInfo.InvariantCulture));
        info.EnvironmentVariables["PYTHONPATH"] = route.SourceDir;
        info.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
        info.EnvironmentVariables.Remove("BRIDGE_NODE_TOKEN");
        info.EnvironmentVariables.Remove("BRIDGE_NODE_ACCESS_KEY");
        if (Simulation) info.EnvironmentVariables.Remove("BRIDGE_HTTP_PROXY");
        else
        {
            info.EnvironmentVariables["CODEX_HOME"] = profile.CodexHome;
            info.EnvironmentVariables["RENDERBRIDGE_CODEX_PROBE_SESSION"] = codexProbeSession;
        }
        if (route.SharedWorker)
            info.Arguments += " --status-port " + new Uri(route.StatusUrl).Port;
        else
        {
            var nodeToken = ReadToken(route.NodeTokenFile);
            if (String.Equals(nodeToken, ReadToken(route.StatsTokenFile), StringComparison.Ordinal))
                throw new InvalidDataException("Worker 和统计的凭据必须独立。");
            info.EnvironmentVariables["BRIDGE_NODE_TOKEN"] = nodeToken;
            if (!String.IsNullOrEmpty(route.NodeAccessKeyFile))
            {
                var deviceKey = ReadToken(route.NodeAccessKeyFile);
                if (deviceKey.Length != 64 || deviceKey.Any(c => !Uri.IsHexDigit(c)) || deviceKey == nodeToken)
                    throw new InvalidDataException("404token 设备凭据格式无效。");
                info.EnvironmentVariables["BRIDGE_NODE_ACCESS_KEY"] = deviceKey;
            }
            if (route.FastUploadRetry) info.Arguments += " --fast-upload-retry";
        }
        return info;
    }

    private ProcessStartInfo BuildManagedStartInfo(string python, string directory, string stopEvent, string args)
    {
        var wrapper = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "managed_worker.py");
        if (!File.Exists(wrapper)) throw new InvalidDataException("接管包缺少 Worker 生命周期组件。");
        string owner;
        using (var process = Process.GetCurrentProcess()) owner = process.Id.ToString(CultureInfo.InvariantCulture);
        return new ProcessStartInfo(python, "-B " + Quote(wrapper) + " " + owner + " " + Quote(stopEvent) + " " +
            Quote(job.Name) + " " + args) { UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = directory };
    }

    private async Task<Dictionary<string, object>> ReadRemoteAsync(RouteProfile route)
    {
        using (var request = new HttpRequestMessage(HttpMethod.Get, route.StatusUrl))
        {
            if (!route.SharedWorker) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", ReadToken(route.StatsTokenFile));
            using (var response = await http.SendAsync(request))
            {
                response.EnsureSuccessStatusCode();
                var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(await response.Content.ReadAsStringAsync());
                if (route.SharedWorker)
                {
                    var expected = RouteProfile.ReadJson(Path.Combine(route.StateDir, "shared-node.json"));
                    var node = Section(data, "node");
                    foreach (var key in new[] { "pool_id", "node_id", "executor_instance" })
                    {
                        var identity = StringValue(expected, key);
                        if (String.IsNullOrEmpty(identity) || identity != StringValue(node, key))
                            throw new InvalidDataException("本机状态与已绑定节点不匹配。");
                    }
                }
                else if (StringValue(data, "binding_id") != route.BindingId ||
                         String.IsNullOrEmpty(StringValue(Section(data, "service"), "worker")))
                    throw new InvalidDataException("404token 统计与已绑定线路不匹配。");
                return data;
            }
        }
    }

    private static bool IsPortListening(int port)
    {
        return System.Net.NetworkInformation.IPGlobalProperties.GetIPGlobalProperties()
            .GetActiveTcpListeners().Any(endpoint => endpoint.Port == port);
    }

    private static string ReadToken(string path)
    {
        if (!File.Exists(path)) throw new InvalidDataException("现有节点或统计凭据文件缺失。");
        var token = File.ReadAllText(path).Trim();
        if (token.Length == 0 || token.Any(c => c < 33 || c > 126))
            throw new InvalidDataException("现有节点或统计凭据不可用。");
        return token;
    }

    private static int WorkerRoots(RouteProfile route)
    {
        var state = Path.GetFullPath(route.StateDir).TrimEnd('\\');
        var matches = new Dictionary<uint, uint>();
        using (var query = new ManagementObjectSearcher("SELECT ProcessId, ParentProcessId, CommandLine FROM Win32_Process WHERE Name='python.exe' OR Name='pythonw.exe'"))
        using (var processes = query.Get())
        {
            foreach (ManagementObject process in processes)
            using (process)
            {
                string command = process["CommandLine"] as string;
                if (String.IsNullOrEmpty(command) || command.IndexOf(route.Module, StringComparison.Ordinal) < 0) continue;
                var args = SplitCommand(command);
                int module = Array.IndexOf(args, "-m");
                int stateArg = Array.IndexOf(args, "--state-dir");
                if (module < 0 || module + 1 >= args.Length || args[module + 1] != route.Module ||
                    !args.Skip(module + 2).Contains(route.Command) || stateArg < 0 || stateArg + 1 >= args.Length ||
                    !String.Equals(Path.GetFullPath(args[stateArg + 1]).TrimEnd('\\'), state, StringComparison.OrdinalIgnoreCase)) continue;
                matches[(uint)process["ProcessId"]] = (uint)process["ParentProcessId"];
            }
        }
        return matches.Count(row => !matches.ContainsKey(row.Value));
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CommandLineToArgvW(string command, out int count);
    [DllImport("kernel32.dll")]
    private static extern IntPtr LocalFree(IntPtr ptr);

    private static string[] SplitCommand(string command)
    {
        int count;
        var pointer = CommandLineToArgvW(command, out count);
        if (pointer == IntPtr.Zero) throw new InvalidOperationException("Cannot inspect process command line.");
        try
        {
            var args = new string[count];
            for (int i = 0; i < count; i++) args[i] = Marshal.PtrToStringUni(Marshal.ReadIntPtr(pointer, i * IntPtr.Size));
            return args;
        }
        finally { LocalFree(pointer); }
    }

    private static string Quote(string raw) { return "\"" + raw.TrimEnd('\\') + "\""; }
    private static Dictionary<string, object> Section(Dictionary<string, object> parent, string key)
    {
        object value;
        return parent != null && parent.TryGetValue(key, out value) ? value as Dictionary<string, object> : null;
    }
    internal static string StringValue(Dictionary<string, object> values, string key)
    {
        object value;
        return values != null && values.TryGetValue(key, out value) ? value as string : null;
    }
    private static object Count(Dictionary<string, object> values, string key)
    {
        object value;
        return values != null && values.TryGetValue(key, out value) && (value is int || value is long) ? value : "—";
    }

    internal void RequestStop()
    {
        lock (lifetimeLock)
        {
            shutdownRequested = true;
            foreach (var worker in owned) worker.Stop.Set();
        }
    }

    internal async Task StopOwnedAsync()
    {
        RequestStop();
        Process[] processes;
        lock (lifetimeLock) processes = owned.Select(worker => worker.Process).ToArray();
        var complete = Task.WhenAll(processes.Select(process => Task.Run(() => process.WaitForExit())).ToArray());
        using (var timeout = new CancellationTokenSource())
        {
            // The active image executors allow up to 600 seconds, followed by upload and delivery.
            if (await Task.WhenAny(complete, Task.Delay(TimeSpan.FromMinutes(12), timeout.Token)) != complete)
            {
                job.Terminate();
                await Task.WhenAll(processes.Select(process => Task.Run(() => StopRemainingProcessTree(process))).ToArray());
            }
            timeout.Cancel();
        }
        await complete;
    }

    private static void StopRemainingProcessTree(Process process)
    {
        if (process.WaitForExit(1000)) return;
        var taskkill = Path.Combine(Environment.SystemDirectory, "taskkill.exe");
        using (var cleanup = Process.Start(new ProcessStartInfo(taskkill, "/PID " + process.Id + " /T /F")
            { UseShellExecute = false, CreateNoWindow = true }))
        {
            if (cleanup == null || !cleanup.WaitForExit(8000) || !process.WaitForExit(3000))
                throw new InvalidOperationException("未能确认受管理的进程树已退出。");
        }
    }

    public void Dispose()
    {
        lock (lifetimeLock)
        {
            shutdownRequested = true;
            foreach (var worker in owned)
            {
                worker.Stop.Set();
                worker.Stop.Dispose();
                worker.Process.Dispose();
            }
        }
        job.Dispose();
        http.Dispose();
    }

    private sealed class ManagedWorker
    {
        internal string Kind;
        internal Process Process;
        internal EventWaitHandle Stop;
    }
}

internal sealed class WorkerJob : IDisposable
{
    internal readonly string Name = @"Local\RenderBridge.Processes." + Guid.NewGuid().ToString("N");
    private readonly Microsoft.Win32.SafeHandles.SafeFileHandle handle;

    internal WorkerJob()
    {
        handle = CreateJobObject(IntPtr.Zero, Name);
        if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
        var limits = new ExtendedLimits();
        limits.Basic.LimitFlags = 0x2000; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (!SetInformationJobObject(handle, 9, ref limits, (uint)Marshal.SizeOf(typeof(ExtendedLimits))))
        {
            var failure = new Win32Exception(Marshal.GetLastWin32Error());
            handle.Dispose();
            throw failure;
        }
    }

    internal void Terminate()
    {
        if (!TerminateJobObject(handle, 1)) throw new Win32Exception(Marshal.GetLastWin32Error());
    }

    public void Dispose() { handle.Dispose(); }

    [StructLayout(LayoutKind.Sequential)]
    private struct BasicLimits
    {
        internal long ProcessTime, JobTime;
        internal uint LimitFlags;
        internal UIntPtr MinimumWorkingSet, MaximumWorkingSet;
        internal uint ActiveProcessLimit;
        internal UIntPtr Affinity;
        internal uint PriorityClass, SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ExtendedLimits
    {
        internal BasicLimits Basic;
        internal ulong ReadOperations, WriteOperations, OtherOperations, ReadBytes, WriteBytes, OtherBytes;
        internal UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern Microsoft.Win32.SafeHandles.SafeFileHandle CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(Microsoft.Win32.SafeHandles.SafeFileHandle job, int type, ref ExtendedLimits limits, uint length);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool TerminateJobObject(Microsoft.Win32.SafeHandles.SafeFileHandle job, uint exitCode);
}
