# Claude 2.1.330 在自定义模型网关下的出站行为

2026-11-21 在 Termux ARM64 运行已安装的 Claude Code 2.1.330 和适配器 1.7.13。上游程序的 SHA-256 为 `986b83557cbd428273c37f35fc08a44fc786077deeb391660884833bc581348a`。测试使用临时配置、假 API 密钥和合成对话。HTTPS 代理在本地终止所有隧道。接收器能检查客户端打算发给各域名的内容。这个实验没有测量 Android 的 TUN 路由或真实账号行为。

## 自定义模型网关

两种模式都将 `ANTHROPIC_BASE_URL` 设为 `https://model.fixture.invalid`。每次对话调用 Bash 和 Read。下表列出本轮本地接收器实际收到的 HTTP 请求数。

| 逻辑目标 | standard | optional-off |
| --- | ---: | ---: |
| 自定义网关的 `/v1/messages` | 3 | 3 |
| `api.anthropic.com` 的 `/api/eval/…` 功能开关查询 | 1 | 1 |
| `api.anthropic.com` 的 `/api/event_logging/v2/batch` 事件批次 | 1 | 0 |

在两次功能开关查询中，`attributes.apiBaseUrlHost` 的值都等于字面主机名 `model.fixture.invalid`。查询中的 `deviceID` 和 `sessionId` 分别等于同一次运行的模型请求中的 `device_id` 和 `session_id`。这里的设备标识来自 Claude 的测试配置。接收器在功能查询的请求头、请求目标和解压后的正文中均未找到测试 API 密钥或提示词原文。

使用默认模型地址的另一组对照也各完成了三次模型请求。该组观察到的事件批次从标准模式的两批降为保护模式的零批。批次数取决于运行场景。

在仓库根目录运行以下命令可重做自定义网关实验。参数 `--output` 应指向一个尚未创建的目录。每个场景的 `report.json` 包含请求目的地、字段相等性和本地代理的 CONNECT 记录。对于设备和会话标识，报告只记录比较结果。[本轮实测数据](observations.json)

```sh
python tests/privacy-dataflow.py \
  --root "$HOME/.local/share/claude-termux/current/runtime" \
  --output build/gateway-replay --custom-gateway
```

## 哪些设置会改变功能查询

核对已安装程序的摘要后，在嵌入的功能模块中定位了该字段的构造。普通 API 密钥路径从 `ANTHROPIC_BASE_URL` 取 URL 的 `host`，其中包括非默认端口。地址未设置、解析失败、解析得到 `api.anthropic.com` 或启动器返回 `diskless()` 时，函数省略字段。程序模块为 `chunk-z0yzer5c.js`，SHA-256 为 `f311260938c9c6033ea4e6c7eb7fcefceb954d63d8562047f2675c68d67fb557`。下面是用真实 CLI 和全新临时配置复测的结果。每次运行都完成了三次模型请求以及 Bash、Read 两个工具调用。

| 启动条件 | 模式 | 官方功能查询数 | 接收器读到的 `apiBaseUrlHost` |
| --- | --- | ---: | --- |
| 未设置模型地址 | optional-off | 1 | 请求中没有该字段 |
| 自定义网关 | standard 和 optional-off 分别测试 | 各 1 | `model.fixture.invalid` |
| 网关使用 8443 端口和私有路径前缀 | optional-off | 1 | `model.fixture.invalid:8443` |
| 自定义网关，`CLAUDE_CODE_GATEWAY_HINT_HEADERS=0` | optional-off | 1 | `model.fixture.invalid` |
| 自定义网关，`CLAUDE_CODE_DISABLE_FEATURE_FLAGS=1` | optional-off | 0 | 没有功能查询 |

带前缀的模型请求确实到达了网关的 `/fixture-private-prefix/v1/messages`。发往官方功能服务的查询不含这个路径、测试密钥或提示词原文。使用默认模型服务时，功能查询会把测试密钥放在同一 HTTPS 服务的 `x-api-key` 认证头中。本轮使用合成凭据，真实账号功能对远程分配的依赖仍待验证。

源码中的候选版请求验收会为 2.1.330 及后续版本运行标准模式和保护模式的自定义网关对照。它比较 HTTP 方法、协议、主机和路径，代理 CONNECT 目标、解析器查询、辅助请求的头与查询参数名，以及各功能接口收到的正文字段。原始路径和次数保存在报告中。比较时忽略重复次数及同类功能端点的 SDK 键轮换。保护模式出现新增项会要求复核，单纯减少项会记入报告并通过这项比较。要判断字段取值的含义、其他账号路径或 Android TUN 路由，还需要各自的验证。[已验基准](../../tests/privacy-gateway-reference.json)

## 后台工具

发布时的验收记录将八次被拒绝的 IPv4 连接归在同一项。使用增加了目标地址、端口和可执行文件记录的测试保护器重跑 `tests/device-smoke.py` 后，后台工具测试和启用 `optional-off` 的后台测试中各有八次 `git-remote-http` 尝试连接 `0.0.0.0:53`，均被拒绝。启用 `optional-off` 的前台工具测试中没有被拒绝的 IP 连接。这些记录无法证明有数据到达公网，也无法评价其他场景的出站行为。

## 隐私规则的升级成本

仓库保留了 Claude 2.1.296、301、303、310、316、317、321、326 和 330 的隐私规则档案。依次比较每两个已验版本中同名角色对应模块的 SHA-256，共有八组比较，同名角色分别有 43、43、43、44、44、44、44 和 44 个。每组相同散列的数量都是零。模块内容的变化可能来自重新打包。判断隐私逻辑或正常功能是否改变，仍要检查相关函数和实际请求。[各版本的规则档案](../../libexec/privacy-profiles) · [2.1.330 升级复核记录](../../docs/audits/2.1.330-privacy-update.json)
