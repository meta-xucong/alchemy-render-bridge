# RenderBridge Windows 管理器 v1.1

一个窗口管理 Alchemy 和 404token / Sub2API 两条线路。打开管理器后，两条 Worker 自动连接并重试。每条线路一次只处理一笔，两条可以同时工作。

工具栏单独显示 Codex 账号状态。Worker 会在接单前用现有登录检查账号和普通用量权限。未登录、使用受限或暂时无法核验时暂停拉取新任务，已经接到的任务继续收尾。登录后账号检查通过会自动恢复接单。

点击 × 收进托盘，Worker 继续运行。双击托盘图标恢复窗口。选择托盘菜单中的「退出 RenderBridge」会停止接新任务，等待本管理器启动的 Worker 完成已接任务，然后关闭 Worker、本机统计服务和管理器。

## 构建 Windows x64 安装包

在仓库的 Git 克隆中使用 Windows PowerShell 5.1、Git 和 x64 .NET Framework 编译器。构建脚本从 NuGet 下载固定版本的 WebView2 SDK 并验证 SHA-256。

    .\launcher\Build-RenderBridge.ps1

输出 `dist/RenderBridge-v1.1-win-x64.zip` 。ZIP 包含管理器、Logo、两条 Worker 的 Python 源码以及锁定的运行时依赖清单。安装包所在 Windows 需要 WebView2 Runtime 和 Python 3.12 环境。

两条 Worker 都从同一次提交的 `src/render_bridge` 构建。打包脚本分别应用 `worker-patches/pool.patch` 和 `worker-patches/pull.patch` ，保留 Alchemy 的 `f6a96273` 引用图片版本以及 404token 的 `20261129-fast-upload-retry` 版本的行为。修改公共源码或线路补丁后，重新打包并运行下方模拟验收。包内的 `source-revision.txt` 记录构建时的提交。

## 复用现有绑定

解压到新目录，使用同一个 Windows 用户。可复用原配置的 Python 环境，也可以准备一个填写给 `-Python` 的新环境。

    py -3.12 -m venv .venv
    .\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements-runtime.txt
    .\Import-RenderBridgeProfile.ps1 -ExistingProfile 'X:\原管理器\takeover.json' -Python (Resolve-Path .\.venv\Scripts\python.exe).Path

导入会读取现有配置，把两条线路的 Worker 源码路径指向新包，继续引用现有状态目录、绑定文件和 Codex 会话。导入生成的 `takeover.json` 和 `provider-stats.json` 只在本机使用。等原管理器处理完任务并从托盘退出后，再打开新目录里的 `RenderBridge.exe` 。

## 404token 节点绑定

打开「404token / Sub2API」页面，点击「绑定节点」。管理器使用原 Alchemy 节点凭据向专用 RenderBridge 节点池核验当前账号。核验成功后，首次登记需要管理员为该节点签发的一次性码。节点码已消费时，重启管理器后点击「继续绑定」即可恢复。

导入时通过 `-ProviderPoolBindingUrl` 指定可信、独立的 HTTPS 节点池。节点池需要启用 `link_alchemy_account`，使用官方 Alchemy Bridge 节点状态核验凭据，以及 Alchemy 签名状态 API 核验归属。设置地址后，专用池将收到当前设备的 Alchemy 节点凭据用于核验。它应与既有 404token Worker 的拉取地址独立配置。绑定记录归专用池所有，接入线上 Alchemy 的积分结算另行配置。

本机绑定可用 `-LocalProviderBindingPool`。专用池跟随管理器的本机状态进程启停，绑定数据存入安装目录的 `provider-binding`。绑定权限由官方 Alchemy Bridge 核验。本机池仅处理绑定，不接收生图请求。

## 模拟验收

在仓库根目录用可运行 WinForms 和 WebView2 的 Windows 桌面会话执行。提供装好 `requirements-runtime.txt` 的 Python 3.12 环境。

    .\launcher\Test-RenderBridgePackage.ps1 -Zip .\dist\RenderBridge-v1.1-win-x64.zip -Python 'X:\venv\Scripts\python.exe' -OutputDirectory .\dist\simulation

测试解压 ZIP，用独立目录、动态本机端口、模拟凭据和 FakeRenderer 启动两个真实 Worker。覆盖首启、模拟断线后的重试、两条状态页、点 × 收托盘、托盘恢复、退出时收尾及清理、退出后重开。报告写到 `fixture/acceptance.json` 。
