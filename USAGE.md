# cproxy 速查

详细排障见 [TROUBLESHOOTING.md](TROUBLESHOOTING.md)。

## 安装

```bash
pipx install '/path/to/clash_proxy[tui]'
```

或：

```bash
./scripts/install.sh
```

`./scripts/install.sh` 会自动尝试一键部署（等价于 `cproxy bootstrap`）。
它默认安装 Textual TUI；只需要 CLI 时可设置 `CPROXY_INSTALL_TUI=0`。它不安装也不刷新
任何 legacy wrapper（相关脚本已随退役删除），也不会覆盖 pip 安装的 `cproxy` 真入口。

默认以 editable 方式安装（开发便利，改动立即生效）。生产环境应使用非
editable 安装，避免未提交的工作区改动直接影响生产命令：

```bash
CPROXY_EDITABLE=0 ./scripts/install.sh
```

安装脚本会按顺序准备默认 GeoIP 数据文件：复用已有的用户级文件 → 复用仓库根目录的 `Country.mmdb`（本机遗留副本，已不入库）→ 从 [meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat) 下载（可用 `CPROXY_GEODATA_DOWNLOAD=0` 关闭）→ 提示手动放置：

- `~/.local/share/cproxy/country.mmdb`

如果缺失，会打印警告，但不会阻塞安装。

## mihomo 二进制

mihomo 的安装/升级统一走 `scripts/install-mihomo.sh`，版本与 sha256 固定在脚本内：

```bash
bash scripts/install-mihomo.sh --check        # 检查已安装版本是否符合固定版本
sudo bash scripts/install-mihomo.sh           # 安装/升级到固定版本（sha256 强制校验）
bash scripts/install-mihomo.sh --fetch-hash vX.Y.Z   # 升级前获取新版本应写入的哈希常量
```

升级到新的 mihomo 版本时，先用 `--fetch-hash` 获取哈希并更新脚本里的
`MIHOMO_VERSION_PIN` / `MIHOMO_SHA256_PIN` 常量，再执行安装。
若 mihomo 正在运行，安装后需重启服务才生效。

## 快照、回滚与一键刷新

`cproxy render` 和订阅更新会在覆盖配置前自动留快照（具备内容 SHA256 智能去重与分级保留阶梯，位于
`~/.local/state/cproxy/snapshots/`）：

```bash
cproxy snapshots                    # 列出快照
cproxy snapshots compact --dry-run  # 演练分级压缩清理，查看拟清理快照
cproxy snapshots compact            # 执行分级压缩清理（保留近期全量、中期按小时/天稀疏采样）
cproxy rollback                     # 回滚到上一份运行配置（运行中会自动重启）
cproxy rollback <快照名>             # 恢复指定快照（含 config 类快照）
```

`cproxy refresh` 把日常维护串成一条命令：更新订阅（配置了
`subscription-url` 或 `--subscription-url` 时）→ render → 重启应用 →
对 `--group`（或配置里的 `refresh-groups`）指定的 select 组做延迟探测，
当前节点失效时自动切到延迟最低的节点：

```bash
cproxy refresh --group PROXY
```

订阅更新只覆盖节点/规则等内容：安全相关键（`program-path`、`secret` 系列、
controller、`allow-lan` 等）即使订阅携带也一律剔除，防止恶意订阅注入；
本地优先键（端口、模式等）保留本地已配置的值；订阅拉取失败不会阻断后续
render 与探测。输出中的订阅地址会脱敏。

## legacy 入口（已退役）

`proxy.sh` 工作流已于 2026-09-11 停用，并于 **2026-10-17 从仓库删除**（退役阶段 3，仓库侧）；
生产入口是 cproxy 用户级链路（见 [README 快速开始](README.md#快速开始)）。
本节保留的对照表仅供**从旧入口迁移**时参考。

- 仓库内已无 legacy 代码：`proxy.sh`、`update_config.sh`、其 helper 脚本、
  `scripts/install-system-commands.sh` 与 legacy systemd 单元均已删除
- **系统侧也已清完**（2026-10-17）：legacy 单元、三个 PATH wrapper、`/usr/local/lib/clash-proxy/`
  payload、`/etc/default/clash-proxy-command*` 与 legacy logrotate 配置均已删除
  （回滚路径 `/root/legacy-system-backup-20261017.tar.gz`）

legacy 子命令与 cproxy **绝大多数同名同义**——`status`、`switch`、`list-nodes`、
`probe-stable-node`、`ai-use`、`guard`、`ai-connections`、`incident` 等直接换成
`cproxy <同名>` 即可。只有两处映射不同：

| legacy | cproxy 等价 |
|---|---|
| `clash-proxy import-subscription <url>` | `cproxy refresh`（订阅更新→渲染→热重载→探测） |
| `clash-proxy menu` | `cproxy tui` |

> ⚠️ 历史上曾存在的 `/usr/local/bin/cproxy-update` 名字形似 cproxy 子命令，实际属于已退役的
> legacy 工作流（现已随阶段 3 清理）；请统一使用 `cproxy refresh` 更新订阅。

若 `cproxy status` 显示 `运行配置    待刷新`，说明用户级 runtime 尚未初始化
（它读 `~/.local/share/cproxy/runtime.yaml`），与 legacy 入口无关。

## 初始化

```bash
cproxy init
```

或直接无参数一键：

```bash
cproxy bootstrap
```

没有可迁移配置时，可直接传订阅地址，避免生成占位配置后无路可走：

```bash
cproxy bootstrap --subscription-url 'https://example.invalid/subscription'
```

配置文件位置：

- `~/.config/cproxy/config.yaml`

常见可调项：

```yaml
program-path: /usr/local/bin/mihomo
api-timeout: 2
external-controller-tls: 127.0.0.1:9443
secret-systemd-credential: controller-secret
# 或使用本地文件引用，避免把真实 secret 写入 YAML:
# secret-file: ~/.config/cproxy/controller-secret
# 或使用 Python keyring 后端:
# secret-keyring-service: cproxy
# secret-keyring-username: controller
audit-journald: true
test-timeout: 5000
connectivity-timeout: 5
```

## 首次启动

```bash
cproxy render
cproxy test
cproxy start
cproxy logs --lines 50
cproxy status
```

GA 本地检查和脱敏支持包：

```bash
cproxy security-check
cproxy security-check --strict
cproxy support-bundle --output /tmp/cproxy-support.tar.gz
cproxy doctor
```

如果 `cproxy test` 提示缺少 `country.mmdb`，先把该文件放到：

- `~/.local/share/cproxy/country.mmdb`

## 用户级 TUI

```bash
cproxy tui
cproxy-tui
```

TUI 是当前 Python/Textual `cproxy` 的用户级控制台，使用 `~/.config/cproxy`、`~/.local/share/cproxy` 和 `~/.local/state/cproxy`。页签包括概览、节点、提供方、连接、AI 路由、订阅、配置、代理环境和日志。耗时请求在后台执行；破坏性操作要求二次确认并在可恢复场景创建备份。代理环境页显示供父 shell 执行的命令，TUI 本身不能修改父进程环境。

## 机器可读输出

状态、查询、诊断、刷新和流量命令支持 `--json`，例如：

```bash
cproxy status --json
cproxy list-groups --json
cproxy doctor --json
```

JSON 顶层稳定字段为 `schema_version`、`command`、`generated_at`、`ok`、
`warnings`、`recommended_actions` 和 `data`。兼容旧脚本时继续使用 `--raw`；两者互斥。

仓库测试统一通过当前 Python 解释器运行，避免命中 PATH 中其它虚拟环境的 `pytest`：

```bash
./scripts/test.sh
./scripts/test.sh tests/test_query_commands.py -q
```

## Shell 补全

候选由隐藏命令 `cproxy __complete` 实时提供：命令名、选项与固定枚举是静态的，
分组名与节点名按需从 controller 拉取（不可达时短超时后静默返回空，不会卡住 `<Tab>`）。

```bash
# bash：装到标准补全目录，新开的 shell 自动生效
cproxy completion bash --install
# 或只在当前会话启用
source <(cproxy completion bash)

# zsh：装到 ~/.zfunc 后还需让 zsh 找到它
cproxy completion zsh --install
```

zsh 还需要在 `~/.zshrc` 加入：

```zsh
fpath=(~/.zfunc $fpath)
autoload -Uz compinit && compinit
```

只想看脚本内容、不写文件时，去掉 `--install`（直接打印到 stdout）。

## 交互式选择

`cproxy switch` 不带参数时进入上下键选择。人读路径走这棵三层树；`cproxy list-groups` / `list-nodes` 默认也按这棵树显示（`cproxy group` 是 `list-groups` 的别名）。`--raw` / `--json` 仍输出 Mihomo 原始组名，供脚本使用：

1. **用途入口**：默认流量（MATCH 指向的主出口组，如 `PROXY`）、AI 出口（`AI-MANUAL` / `AI-GEMINI` / `AI-CLAUDE`）、各附加订阅、`GLOBAL`（若有）。`AI-US` / `AI-SG` 只给自动策略用，不在这一层。
2. **地区 / 自动**：该入口下的国家选择器和自动策略。`Enter` 进入 selector 地区；`url-test` / `fallback`（自动）直接切过去。AI 出口这一层的国家是按节点分桶，没有第二套 `🇯🇵 Japan` 组。
3. **节点**：该地区下的真实节点。面板信息节点（剩余流量 / 套餐到期）已剔除，用量看 `cproxy status` 的订阅区块。

默认流量用中文国家组（`日本` / `美国` 等）；AI 出口直接挂对应节点。两者不共用 selector，改默认流量的日本节点不会连带改 AI 出口。附加订阅与主订阅同级——切附加订阅只改该组，不会改 MATCH。要把某家机场当默认出口，应在「默认流量」那一层选节点，而不是把入口挂进主出口组。TUI 导入附加订阅默认不填挂载目标。

**基本操作：**
- `↑↓` 或 `j k` 移动光标，`Enter` 确认
- 入口列表：`q` / `Esc` / `Ctrl-C` 取消整个切换
- 地区 / 节点列表：`←` / `q` / `Esc` 返回上一级（`Ctrl-C` 同样先回到入口列表）

**搜索/过滤：**
- `/` 进入搜索模式，输入即时过滤候选列表（模糊匹配，大小写不敏感）
- 搜索时 `↑↓` 仍可在过滤结果中移动，`Enter` 确认当前选中
- `Esc` 退出搜索恢复完整列表，`Backspace` 删除末位字符（空查询时退出搜索）

**视觉增强：**
- 节点延迟着色：≤200ms 绿色、≤500ms 黄色、>500ms 或超时红色、无记录暗灰
- 当前活跃节点标 `✓`，便于识别切换前的出口
- 列表超出窗口时显示 `▲`/`▼` 滚动提示与剩余项数
- 标题行含位置指示 `[3/15]`，搜索过滤后显示 `[2/5｜共15]`
- 底部显示按键提示行

**切换结果：**
- 切换后显示 `旧选择 → 新选择` 对比，附延迟信息
- 重选同一节点时显示 `当前选择: 节点名`

**降级行为：**
- 带全参数时行为与以往完全一致；只给一个参数仍按原来的「缺少必需参数」报错
- 第一层只列出用途入口（默认流量 / AI 出口 / 附加订阅 / GLOBAL），不含 AI 地区池
- 在管道等非交互终端下退化为「打印可选入口 + 退出码 2」，不会挂起等待输入

## AI 路由

查看状态：

```bash
cproxy ai-status
cproxy ai-status --raw
cproxy current "AI-MANUAL"
cproxy current "AI-MANUAL" --raw
```

查看候选项：

```bash
cproxy list-groups
cproxy group
cproxy list-groups --raw
cproxy list-nodes
cproxy list-nodes "AI 出口"
cproxy list-nodes "AI-MANUAL" --raw
```

手动切换：

```bash
cproxy switch                         # 交互式选择用途入口与节点
cproxy switch "AI-MANUAL" "<节点名>"   # 直接切换指定组到目标节点
```

检查延迟：

```bash
cproxy test-group "AI-AUTO"
cproxy test-group "AI-AUTO" --raw
```

后端策略：

- `current/list-groups/list-nodes`：API 优先，API 不可达时回退 `runtime.yaml`
- `ai-status/test-group/switch`：只依赖 API
- `ai-status` 默认还会通过本地代理探测 `chatgpt.com`、`api.openai.com/v1/models` 与 Gemini API。面板以三张表给出：**AI 出口**（通用 / 备用 / Gemini / Claude 的节点、延迟、状态）、**连通性**、**候选池**（各池的候选数与当前指向，只讲拓扑不列延迟）。探测失败只做 1 次重试（单次 3 秒）——看门狗另用更宽的预算（5 秒 × 2 次），因为误判会触发真实切换

如需覆盖探测地址或调整面板的探测预算：

```yaml
ai-chatgpt-url: https://chatgpt.com
ai-openai-api-url: https://api.openai.com/v1/models
ai-gemini-api-url: https://generativelanguage.googleapis.com/v1beta/models
ai-probe-timeout: 3   # 面板单次探测超时（留空则用默认 3 秒）；看门狗的预算不受此项影响
```

## 稳定性探测

多轮延迟探测，找出组内最稳定的叶子节点；可选自动切换：

```bash
cproxy probe-stable-node                          # 默认 AI-MANUAL, codex profile
cproxy probe-stable-node AI-MANUAL --profile chatgpt --strategy aggressive --rounds 3
cproxy probe-stable-node --url https://github.com --timeout 5000
cproxy probe-stable-node --switch                 # 合格时自动切换
cproxy probe-stable-node --raw                    # TSV 格式，适合脚本消费
```

选项：

- `group`（位置参数，默认 `AI-MANUAL`）：目标代理组
- `--profile`：`codex`（默认）/ `chatgpt` / `github` / `claude` / `gemini`，预设探测 URL 和策略
- `--strategy`：`conservative` / `balanced` / `aggressive`，覆盖 profile 默认策略
- `--url`：自定义探测 URL
- `--rounds`：探测轮数（默认由策略决定，conservative 为 5 轮）
- `--timeout`：单次延迟测试超时（毫秒，默认 8000）
- `--switch`：探测完成后，若推荐节点合格则自动切换
- `--raw`：TSV 输出（GROUP / PROFILE / STRATEGY / ROUNDS / URL / CURRENT / CURRENT_STABLE / STABLE / BEST / SWITCH 或 SKIP_SWITCH / NODE 前缀）

算法要点：

- 递归展开嵌套组到叶子节点，跟踪当前叶子，带 cycle 保护
- 每轮淘汰排名下半的节点（保留当前节点）
- 稳定门槛：全成功 + 最大/平均延迟不超过策略阈值
- 当前节点也稳定时，按绝对值和比例防抖，避免频繁切换
- `--switch` 时按嵌套路径反序切换（从最内层组到最外层组）

## 命令级代理

输出环境变量：

```bash
cproxy proxy-env
```

仅让单条命令走代理：

```bash
cproxy with-proxy curl https://chatgpt.com
cproxy with-proxy env | rg "^(HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|NO_PROXY)="
```

打开临时代理 shell：

```bash
cproxy proxy-shell
```

如果 shell 参数以 `-` 开头，要显式加 `--`：

```bash
cproxy proxy-shell -- -c 'env | rg PROXY'
```

## 连通性与状态

```bash
cproxy test
cproxy logs
cproxy logs --lines 200
cproxy status
cproxy status --raw
```

说明：

- `test` 会先校验当前运行进程是否属于 `cproxy`
- `test` 会检查默认 GeoIP 数据文件 `~/.local/share/cproxy/country.mmdb`
- `stop` 和 `restart` 也会做同样的 ownership 校验

## 用户级 systemd

安装用户级服务：

```bash
./systemd-user/install-systemd-user.sh
```

查看状态：

```bash
systemctl --user status cproxy.service --no-pager -l
systemctl --user status cproxy-refresh.timer --no-pager -l
```

为其它用户级服务生成代理 drop-in 指引：

```bash
./systemd-user/generate-proxied-service.sh my-service
```

## 旧目录迁移

```bash
cproxy migrate-from-legacy /root/clash_proxy
```

只迁移必要配置，不迁移旧日志、PID 和临时文件。

## 输出模式

默认输出面向人类阅读，`--raw` 只用于脚本消费。

默认输出区块已统一为：

- `摘要`
- `资源`
- `流量`
- `路径`
- `连通性`
- `AI 出口`
- `候选池`
- `列表`
- `结果`

其中不同命令只显示自己需要的区块，`--raw` 保持原始稳定格式。
开启图标时（`CPROXY_ICONS=1` 或配置 `output-icons: true`）区块标题带 `▸` 前缀。
`status` 的流量区块带统计窗口限定词，实际渲染为 `流量 (今日)`。

`status` 的 `流量` 区块除今日总量/代理/直连外，还给出「按进程」明细：

- 默认显示前 5 个进程，`--top N` 调整，`--no-process` 关闭
- 每行包含占总流量比例，以及按链路拆分的 `代理↓ / 代理↑ / 直连↓ / 直连↑` 四个字节列
  （`直连 = 总量 − 代理`）。用字节而非单个代理占比，是为了让 `0 B` 与 `324 MB`
  这种量级差异直接可见——占比 0.1% 的进程在百分比下几乎看不出量
- 进程路径按需压缩（`$HOME` → `~`，超长时跳过 `node_modules`/`bin`/版本号等
  噪声段、保留辨识尾段并前缀 `…/`）

`status` 的 `摘要 · 核心运行 (资源与路径)` 区块展示 `连接`/`运行时间`/`内存`/`日志`，
其中后三项来自本机 `/proc`（或 Windows `ctypes`）只读采集，取不到时该项自动省略（不影响其余输出）。
当运行实例加载的 runtime 内容已落后于磁盘当前版本时，多显示一行
`配置时效    运行实例未跟随最近一次 render`（比对启动时记录的内容指纹，
路径恒定故不能靠路径差异判断）。

常用运维命令补充：`cproxy verge`（Clash Verge 旁路状态/安装/守护）、`cproxy why`（规则命中追踪）、`cproxy ban` / `unban`（节点屏蔽）、`cproxy rule`（自定义置顶规则）、`cproxy flush`（清理陈旧连接）、`cproxy benchmark`（订阅健康评分卡），均已支持 `--json` 输出结构化信封。

着色规则：

- 默认启用
- 可通过 `FORCE_COLOR=1 cproxy status` 强制开启
- 可通过 `CPROXY_COLOR=always|never|auto` 明确控制
- 可通过 `NO_COLOR=1` 禁用颜色
- `cproxy` 默认启用状态 icon，可通过 `CPROXY_ICONS=0` 或配置 `output-icons: false` 关闭
- 错误输出（stderr）与标准输出共用同一套开关，整条消息着色
- 脚本场景优先使用 `--raw`

帮助与报错同样保持中文：

- `cproxy`（不带参数）与 `cproxy --help` 都按功能分组列出命令
- 命令名或取值范围写错时给出「您是不是想输入 X」的建议
- 用法错误的退出码仍是 2，业务错误仍是 1（`--raw` 契约与退出码均未变动）

对应配置项：

```yaml
output-color: always
output-icons: true
```

适合脚本消费的命令：

```bash
cproxy status --raw
cproxy ai-status --raw
cproxy list-groups --raw
cproxy list-nodes "AI-MANUAL" --raw
cproxy current "AI-MANUAL" --raw
cproxy test-group "AI-AUTO" --raw
```

## AI 出口独立分组、看门狗与保活网关

`cproxy` 自动维护三条独立的 AI 出口策略组（配置偏好键：`ai-manual-prefer`、`ai-gemini-prefer`、`ai-claude-prefer`）：

- **`AI-MANUAL`**：OpenAI / Codex / Copilot 及通用 AI 流量；
- **`AI-GEMINI`**：Google / Gemini / Cloud Code / Antigravity 流量（自动跳过地区受限节点）；
- **`AI-CLAUDE`**：Anthropic / Claude Code 流量（覆盖 `api.anthropic.com`、`claude.ai`、`claude.com`、`claudeusercontent.com`、`platform.claude.com`，自动排除香港并对 403/风控节点做 12h 隔离）。

常用 AI 调度与保活命令：

```bash
# 按场景自动匹配对应出口组并探测切流（claude→AI-CLAUDE, gemini→AI-GEMINI, codex→AI-MANUAL）
cproxy ai-use claude
cproxy ai-use gemini
cproxy ai-use codex

# 执行语义看门狗（20s timer 自动驱动，支持 --dry-run）
cproxy ai-watch

# 多轮稳定度重排全部 AI 出口并热重载（30m timer 自动驱动）
cproxy ai-rebalance

# 启动本地 :7895 HTTP/2 & WebSocket PING 保活网关（--upstream-port 默认自动读取 config.yaml 的 mixed-port）
cproxy h2-keepalive --daemon
```

## Windows / Clash Verge (Rev) 旁路模式

在 Windows 上可由 Clash Verge (Rev) 管理 Mihomo 内核与界面，`cproxy` 以旁路模式提供策略注入、守护看护与偏好双向同步：

```powershell
# 一键安装、注入 Script.js、注册后台计划任务并验证状态（或直接双击 setup-windows-verge.bat）
.\scripts\windows\install-verge-task.ps1

# 日常核验控制面、策略组、:7895 保活网关、守护心跳与近期切流
cproxy verge

# 单步执行一次看护/重排，或手动导出预处理脚本
cproxy verge once
cproxy verge script --output clash-verge-script.js
```

在 Clash Verge GUI 中手动切换 AI 出口叶子节点后，后台守护进程会自动将其同步回 `config.yaml` 的 `ai-*-prefer` 与 `Script.js`。

## 日常运维增强命令

```bash
# 追查域名/IP/进程命中的分流规则与实际出口链路
cproxy why api.anthropic.com --process claude

# 临时或永久屏蔽故障节点，或解除屏蔽（加 --apply 立即重渲染热重载）
cproxy ban "香港 01" --hours 24 --reason "403风控" --apply
cproxy unban "香港 01" --apply

# 免改 YAML 添加/删除置顶自定义分流规则
cproxy rule add perplexity.ai ai --apply
cproxy rule list
cproxy rule remove perplexity.ai --apply

# 精准断开分裂出口或指定目标（ai/gemini/claude/域名/进程/all）的陈旧长连接
cproxy flush --stale
cproxy flush claude

# 查看各订阅源健康度评分卡 / 实时网速 / 出口 IP 纯净度
cproxy benchmark
cproxy speed --watch
cproxy ip-check

# 导出（可选脱敏）与导入配置/规则/屏蔽/排序 Bundle
cproxy export --output backup.yaml --redact
cproxy import backup.yaml --apply

# 配置 Webhook 或桌面告警通知 / 输出 Shell 或 tmux 状态栏片段
cproxy notify set --webhook "https://hooks.example.com/..."
cproxy notify test
cproxy prompt --format full
```
