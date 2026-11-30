# 404token 专用节点池

本功能在 RenderBridge 端提供独立执行库、共享节点池和 OpenAI Images 接口。通过 `ProviderPoolStore` 和 `create_provider_pool_app` 显式创建服务。常规 Alchemy 和 RenderBridge 启动入口继续使用原来的调度。

## 绑定与计奖

- 管理员用已核实的 Alchemy 节点身份签发一次性池邀请码。登记时再次核对原节点身份和归属。节点登记后沿用 Alchemy 的奖励绑定挑战，领取者必须与原绑定账号一致。服务端读回绑定成功后才允许该节点参与调度。
- Worker 使用共享池原有的心跳、领取、开工和上传回执接口。RenderBridge 每次只留一个短时接单预留，要求节点有新鲜的拉取和账号通过证据。开工许可和接单超时走同一份 SQLite 状态。只有拿到开工前撤销凭证，Facade 才返回可切换备用的 503。
- 一旦发出开工许可，超时或结果暂时不可读时沿用现有 Facade 的 409 响应。同一个稳定请求标识沿用原任务。调用方未透传稳定标识时，两个独立 HTTP 请求仍不可可靠关联。
- Facade 完整发送图片响应后提交原任务的交付回执。可信结算方还需核实该回执的计奖资格。一张回执和一笔资格凭证各只能用一次。奖励读接口对账号绑定后的有效张数累计，转入继续使用 Alchemy 原有接口和钱包的累计水位。

## 隔离验收

在 RenderBridge 仓库根目录，使用安装了锁定测试依赖的 Python 环境。变量指向本机现有 Alchemy 的奖励接口源码，以便测试实际的绑定与转入路由。

    $env:PYTHONPATH = (Resolve-Path .\src).Path
    $env:ALCHEMY_NODE_REWARD_SOURCE = '本机 Alchemy 源码目录\src_skeleton\app\integrations\render_bridge\node_rewards.py'
    python -B -m pytest -q -s -p no:cacheprovider tests/test_provider_pool.py

测试在新建的临时执行库里运行。两个 Worker 通过 Bridge Node API 轮询，使用合成 PNG 完成上传。模拟网关根据现有上游错误类别决定是否切备用。两个 aiself 测试账号走现有 Alchemy 奖励路由，身份会话及 Veyra 钱包均用本地夹具。测试覆盖邀请码重放、跨账号绑定拒绝、全忙立即切备用、开工后超时防重、重启后过期预留、回执和计奖凭证去重、账号归属与重复转入。

本阶段的验收接线包含本地身份会话、测试资格凭证和模拟钱包。接入真实环境前需要验证生产用的 Alchemy 挑战归属读取、可信计奖凭证、现有网关的完整重试行为和 Provider 健康端点兼容性。
