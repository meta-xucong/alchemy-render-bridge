# RenderBridge Windows 管理器 v1.1

一个窗口管理 Alchemy 和 404token / Sub2API 两条线路。打开管理器后，两条 Worker 自动连接并重试。每条线路一次只处理一笔，两条可以同时工作。

## 新电脑首次使用

以下步骤适用于已经写入 404token 专用池地址的 Windows x64 安装包。第二台及后续电脑使用同一个原始 ZIP，每台分别申请、登记并绑定自己的 Alchemy 节点。

1. 在目标电脑完整解压 ZIP，双击 `RenderBridge.exe`。首次运行引导自动检查环境。包内提供 Python 3.12、锁定的 Worker 依赖和 WebView2 离线安装器。已有 WebView2 会直接复用，Python 环境保存在当前用户的 `%LOCALAPPDATA%\RenderBridge\Runtime`。
2. 在该电脑安装 Codex CLI。引导中点「登录 Codex」，用该电脑接单时使用的账号登录。Codex CLI 和登录会话由用户在目标电脑准备。r3 单机回传使用的 CLI 版本为 `0.163.0`。
3. 在 Alchemy 页面为这台电脑申请节点，按页面提供的步骤在这台电脑完成节点登记和账号绑定。回到引导，点「继续使用 Alchemy 节点」。引导优先读取本机默认位置的节点配置。如果打开文件选择窗口，选择这台电脑已有 Alchemy 线路的 `takeover.json`。
4. 打开「404token / Sub2API」页面，等待显示「节点已绑定」并确认 Codex 账号可用。继续使用 Alchemy 节点即授权这台电脑接收专用池任务。404token 节点会自动登记，无需另填 Token、邀请码或 Provider 地址。

在不同电脑之间传递原始 ZIP 即可。各自的 `takeover.json`、节点状态目录和 Codex 登录凭据留在本机。更换或增加电脑时重复以上步骤。同一专用池中的电脑可分别接单，管理员可用每笔任务的执行节点和交付回执核对。

## 日常运行

工具栏单独显示 Codex 账号状态。Worker 会在接单前用现有登录检查账号和普通用量权限。未登录、使用受限或暂时无法核验时暂停拉取新任务，已经接到的任务继续收尾。登录后账号检查通过会自动恢复接单。

点击 × 收进托盘，Worker 继续运行。双击托盘图标恢复窗口。选择托盘菜单中的「退出 RenderBridge」会停止接新任务，等待本管理器启动的 Worker 完成已接任务，然后关闭 Worker、本机统计服务和管理器。

如果 404token 停在「已绑定 · 待核验」，先确认这台电脑在 Alchemy 侧的账号绑定可用，再检查网络及 Codex 登录状态。节点登记和回图都需要联网。

## 构建 Windows x64 安装包

在 Git 克隆中使用 Windows PowerShell 5.1、Git、x64 .NET Framework 编译器和 CPython 3.12 x64。下载 [Python 3.12.10 Windows embeddable package (64-bit)](https://www.python.org/downloads/release/python-31210/) 和 [Microsoft Evergreen Standalone Installer x64](https://developer.microsoft.com/en-us/microsoft-edge/webview2/)。

    python -m pip --isolated download --only-binary=:all: --require-hashes -r requirements-runtime.txt --dest .\wheels
    .\launcher\Build-RenderBridge.ps1 -BuildPython (Get-Command python.exe).Source -PythonEmbedZip .\python-3.12.10-embed-amd64.zip -WebView2OfflineInstaller .\MicrosoftEdgeWebView2RuntimeInstallerX64.exe -WheelDirectory .\wheels

构建验证 Python 和 WebView2 安装器的固定 SHA-256、Microsoft 安装器签名和锁定的 Windows wheels。微软下载链接会滚动更新，要升级随包 WebView2 时应核对下载的 x64 完整安装器，再更新构建脚本中的哈希并重复验收。可通过 `-VerifiedSdkPackage` 使用已核验的 SDK 文件，默认从 NuGet 获取固定版本。输出的 ZIP 包含管理器、两条 Worker、独立引导和两个离线运行时文件。构建输出整个 ZIP 的 SHA-256。

两条 Worker 都从同一次提交的 `src/render_bridge` 构建。打包脚本分别应用 `worker-patches/pool.patch` 和 `worker-patches/pull.patch` ，保留 Alchemy 的 `f6a96273` 引用图片版本以及 404token 的 `20261129-fast-upload-retry` 版本的行为。修改公共源码或线路补丁后，重新打包并运行下方模拟验收。包内的 `source-revision.txt` 记录构建时的提交。

## 同一台电脑升级

先从托盘退出旧管理器并等待在途任务完成。将新包解压至新目录，在同一 Windows 用户下从引导复用本机 Alchemy 节点或导入旧管理器的本机配置。也可执行脚本导入。

    $python = .\Prepare-RenderBridgeRuntime.ps1
    .\Import-RenderBridgeProfile.ps1 -ExistingProfile 'X:\原管理器\takeover.json' -Python $python

导入生成的 `takeover.json` 只在本机使用。完成后运行新目录里的 `RenderBridge.exe`。

## 404token 节点绑定

### 自动登记到一个服务端池

管理员在可信的 HTTPS 入口下运行同一个 Provider 服务，可以使用独立域名或同一域名下的 `/renderbridge-pool`。
在 Sub2API 添加普通 OpenAI API Key 账号，将 Base URL 指向该池的 `/v1`，API Key 使用服务的 `RENDERBRIDGE_PROVIDER_API_TOKEN`，模型填 `gpt-image-2`。例如部署在 `/renderbridge-pool` 时填 `https://your-provider.example/renderbridge-pool/v1`。该入口提供 `GET /v1/models`、`POST /v1/images/generations` 和 `POST /v1/images/edits`。服务端运行命令：

    uvicorn render_bridge.provider_pool_api:configured_app --factory --host 127.0.0.1 --port 8787

服务读取 `RENDERBRIDGE_PROVIDER_` 前缀的 `STATE_DIR`、`API_TOKEN`、`CONTROL_TOKEN`、
`REWARD_READ_TOKEN`。`STATE_DIR` 必须是专用的绝对路径。启用自动登记时设置
`RENDERBRIDGE_PROVIDER_AUTO_BINDING=1`。仅自动登记的服务直接通过官方 Alchemy Bridge 核验节点与账号归属。
如果需要兼容原来的手工绑定，配置 `ALCHEMY_STATUS_SECRET`，并使它与 Alchemy 归属查询接口约定的签名密钥匹配。
`RENDERBRIDGE_PROVIDER_CONFIRMATION_SECONDS` 控制首次任务交接的窗口，默认 1.5 秒，最大 2 秒。r3 自动登记节点取到任务后，获得一次 30 秒的预检和开工窗口，真正开始执行仍需开工许可。`RENDERBRIDGE_PROVIDER_COMPLETION_TIMEOUT` 控制图片接口等待总时长，默认 180 秒，最大 600 秒。

启用服务内 API 切换时，同时配置 `RENDERBRIDGE_PROVIDER_IMAGES_API_BASE_URL` 和 `RENDERBRIDGE_PROVIDER_IMAGES_API_KEY`。使用独立的 HTTPS Images API 地址，Base URL 以 `/v1` 结尾。该账号须能用同一模型提供文生图和编辑，并原生支持所需质量及尺寸。须将此地址配置为独立上游，避免经由指向本池的 Sub2API 分组回流。常规单张请求优先使用可执行该请求的节点。显式质量档位、精确像素尺寸、遮罩或节点容量不足时由独立 API 执行，保留原有图片参数、参考图顺序和字节。节点路线支持 PNG、JPEG、WebP 交付，保留节点原图。当前入口支持同步 Images 请求。

使用服务内切换时，在对应 Sub2API 图片分组为该模型只配置该账号，关闭账号池重试，并让外层 HTTP 超时覆盖服务等待窗口。没有可用节点或确认预留已撤销时可以切换。节点已开工、独立 API 响应超时等状态不明的情况返回 HTTP 409。直接调用可传稳定的 `Idempotency-Key`；同键、同参数的独立 API 请求可重放缓存结果，缓存最多保留 24 小时并受总字节数限制。缓存淘汰后仍保留执行记录以防重。经过网关时，同键重放取决于网关是否转发该请求头。

上线验收使用原版 Sub2API 和单一 RenderBridge 上游。依次验证 `quality=high, output_format=png` 文生图、带参考图的精确尺寸编辑、无合格节点时自动切换，以及发出开工许可后断连只产生一次执行。核对实际图片格式和像素尺寸，并确认两种 API 切换场景没有向节点发出开工许可。

安装包构建时可通过 `-ProviderPoolOrigin 'https://404token.xyz/renderbridge-pool'` 写入经过确认的服务地址。
已有包可运行：

    .\Import-RenderBridgeProfile.ps1 -ExistingProfile 'X:\本机Alchemy配置\takeover.json' -Python $python -ProviderPoolBindingUrl 'https://专用域名' -AutomaticProviderBinding

自动模式使用官方 Alchemy Bridge 核验本机节点和账号归属。404token 节点凭据由本机设备密钥派生，
服务端只保存凭据哈希。登记和续期使用相同身份。账号核验失效后最多 60 秒停止新派单，已开始的任务
仍可完成回传。正式切换前先让旧 Worker 收尾。此模式的 404token 页展示本机节点状态和执行次数。

构建未提交的验收预览时使用 `-IncludeWorkingTreeWorkerChanges`，包内会记录 Worker 源码底座和
补丁哈希。

截至 2026-12-03，r3 已在专用池完成一台 Windows 实机的 Alchemy 绑定、404token 自动登记、接单及真实图片回传。使用同一请求键重新读取时得到 HTTP 200，返回图片与本机原图一致。双机实测待验收，现有 Provider 继续走原线路。

### 手动绑定

打开「404token / Sub2API」页面，点击「绑定节点」。管理器使用原 Alchemy 节点凭据向专用 RenderBridge 节点池核验当前账号。核验成功后，首次登记需要管理员为该节点签发的一次性码。节点码已消费时，重启管理器后点击「继续绑定」即可恢复。

导入时通过 `-ProviderPoolBindingUrl` 指定可信、独立的 HTTPS 节点池。节点池需要启用 `link_alchemy_account`，使用官方 Alchemy Bridge 节点状态核验凭据，以及 Alchemy 签名状态 API 核验归属。设置地址后，专用池将收到当前设备的 Alchemy 节点凭据用于核验。它应与既有 404token Worker 的拉取地址独立配置。绑定记录归专用池所有，接入线上 Alchemy 的积分结算另行配置。

本机绑定可用 `-LocalProviderBindingPool`。专用池跟随管理器的本机状态进程启停，绑定数据存入安装目录的 `provider-binding`。绑定权限由官方 Alchemy Bridge 核验。本机池仅处理绑定，不接收生图请求。

## 模拟验收

在仓库根目录用可运行 WinForms 和 WebView2 的 Windows 桌面会话执行。使用离线引导返回的 Python 路径可同时验收包内运行时。

    .\launcher\Test-RenderBridgePackage.ps1 -Zip .\dist\RenderBridge-v1.1-win-x64.zip -Python 'X:\venv\Scripts\python.exe' -OutputDirectory .\dist\simulation

测试解压 ZIP，用独立目录、动态本机端口、模拟凭据和 FakeRenderer 启动两个真实 Worker。覆盖首启、模拟断线后的重试、两条状态页、点 × 收托盘、托盘恢复、退出时收尾及清理、退出后重开。报告写到 `fixture/acceptance.json` 。
