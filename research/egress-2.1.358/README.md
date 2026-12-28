# 在 Termux 复测 Claude Code 的请求内容

[复核报告](../../docs/cli-privacy-2.1.358.md)解释了哪些字段在第一次模型请求时就会出现，
哪些来自可选事件，以及这两类数据和远程功能查询的关系。
[观测记录](observations.json)保留了 2.1.358 和 2.1.354 的对照结果、字段名和测试标记类别。

## 复测 19 个场景

从本仓库根目录运行。需要已通过验收的 ARM64 Termux 安装，安装模式为
`optional-off`，系统支持安装器使用的测试保护器。临时标准对照需要约 330 MiB 额外空间。
测试期间保持安装目录不变。脚本拒绝覆盖已有文件。

```bash
out=$(mktemp -d)
python3 -B research/egress-2.1.358/review.py \
  --root "$HOME/.local/share/claude-termux/current/runtime" \
  --report "$out/review.json"
```

使用自定义数据目录时，把 `--root` 指向对应版本的 `runtime` 目录。两版可以分别运行。
脚本先验证安装文件，生成临时标准对照并验证完整摘要。它不会重装或更改日常运行的模式。
所有用例都使用临时的 HOME、Git 仓库、本地测试证书、合成凭据和回环接收器。
保护器限制测试进程树的外部网络访问，在程序退出时回收子进程。
该保护器只用于自有测试，无法隔离恶意代码。

`--report` 生成单个版本的观测记录。检查退出码、`fixture.ready`、
`fixture.all_descendants_reaped` 和每项的 `passed`。正常的合成对话有三次主模型请求，
依次对应首次提问、命令输出和 Read 结果。脚本检查本地接收器是否记录了每一次请求，
并核对标准对照是否触发了初始化事件和命令行参数事件。

- `default` 只提供测试 API 密钥。`account` 同时预置账号资料。`oauth` 改用无效的测试令牌。
- `gateway` 使用带路径和非默认端口的测试域名。`flags-off` 关闭远程功能查询。
- `git-env` 和 `git-setting` 分别通过环境变量和设置关闭自动 Git 提示。
- `posture` 由模拟服务显式打开待验证的条件性功能，不代表真实账户所获配置。
- `bare` 检查 API 密钥模式下的 `--bare`。`standard` 后缀表示标准对照，其余用例使用保护模式。

## 阅读记录

`observations.json` 汇总了两次独立运行。每个场景的 `events` 取自 2.1.358，
`prior_events` 取自 2.1.354。`first_request` 只统计首次模型请求的正文，模型请求头单列在
`model_header_markers`。各通道的 `observed_markers` 合并正文、已解析的事件字段和请求头。
`commit_0` 是六个测试提交中最早的一条。`account_email` 和 `git_email` 是不同标记。
仅靠标记匹配不能检出任意编码、哈希或其他转换。

`comparison` 列出逐项相同的观测和有次数差异的路径。`sample_fields` 给出代表性字段，
省略重复字段集合、原始请求、凭据和标识值。事件和后台请求次数可能随时序变化。
`separate_2.1.358_checks` 为额外的官方文件字符串扫描和三次系统调用分类统计。
这两项独立检查没有包含在上述 19 个场景的复测命令中。
文件字符串按 ASCII 大小写折叠后分别匹配 UTF-8 和 UTF-16LE。系统调用按
`openat`、`openat2` 的路径、`uname` 和执行文件名分类，只能反映访问尝试。

在全新保护模式安装上再次执行了完整的 19 个场景。两次的首条请求标记、身份关联、
请求头标记、路径集合及是否收到事件都一致。复测时有三次辅助请求到达后客户端提前断开，
接收器回写响应时报告了 `BrokenPipeError`。两次各完成 57 个主模型请求。
观测记录采用第一次运行的计数。

## 单独复测 21 个官方开关组合

```bash
out=$(mktemp -d)
python3 -B research/egress-2.1.358/switches.py \
  --root "$HOME/.local/share/claude-termux/current/runtime" \
  > "$out/switches.json"
```

[开关实验记录](official-switches.json)列出了使用标准模式和保护模式的模拟 OAuth 实验，
以及标准模式的自定义网关实验。每个场景最多设置一个变量。先独立运行的 17 个场景与这次
重复的场景在首条请求标记、事件与功能查询是否出现、请求路径集合上相同。两轮的事件数不同。

安装验收要求标准对照发出事件和功能查询，并且没有全局关闭变量。单独测量官方开关时会
故意改变这些条件，脚本将相应的诊断保存在 `differences_from_default_checks` 中。
出现其他诊断、程序未正常退出、原生映射未确认、模型请求不完整或工具测试失败时停止。
这组实验不参与安装验收。标准错误流会显示计数和保护器摘要，检查子进程回收状态后再解读结果。
本轮有七次辅助请求到达后客户端提前断开，接收器写回响应时报告了 `BrokenPipeError`。
这些请求按收到计数，不能据此断定客户端成功处理了响应。63 个主模型请求及其工具链均完成。
