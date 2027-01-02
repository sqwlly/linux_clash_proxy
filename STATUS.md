# 项目状态

更新日期：2027-01-02

## 当前阶段

**v1.2.0 全面质量收口已完成**：`proxy.sh` legacy 工作流已于 2026-10-17 完成阶段 3 退役并彻底移除；2026-11-29 完成全仓库安全、路由、并发、Windows 跨平台、架构解耦、打包卫生与 CI/文档同步加固。

- `clash-proxy.service`（系统级，proxy.sh 编排）此前已 `disable --now`；**2026-10-17 随阶段 3 删除单元文件**（系统侧回滚入口见文末「已知遗留项」）
- 2026-09-15 补齐阶段 2 的一处遗漏：`clash-proxy-refresh.path` 此前仍是 `active (waiting)`——它 9-10 启动，而阶段 2 只 `disable --now` 了 `clash-proxy.service`，没停这个独立 unit，导致它持续监听 `/root/clash_proxy/config.yaml`，一旦该文件变化就会拉起 legacy 刷新流程去操作已由 cproxy 接管的运行时。已 `stop`（未 disable、未删文件，回滚 = `systemctl start`）。**至此 legacy 侧全部 unit 为 `inactive` + `disabled`，系统内无任何 legacy 组件在运行**
- 同批完成 README / USAGE 的入口描述改写：原文写「截至 2026-05-14……生产入口仍是 root 级 `clash-proxy.service`」，与 9-11 已切换的事实相反，会把排障带反方向；现以 cproxy 为唯一生产入口陈述，legacy 侧改为带状态的对照表（Gate 4 主体完成）
- 同日完成 legacy 入口的**弃用警告与安装解耦**：三个 legacy wrapper（`clash-proxy` / `clash-proxy-update` / `cproxy-update`）调用时向 stderr 打印警告并指向 cproxy 等价命令，`./proxy.sh` 直接调用同样提示（经 wrapper 时去重）；`scripts/install-system-commands.sh` 与 `systemd/install-systemd.sh` 改为**默认不装** legacy（`--with-legacy` 才装，后者始终安装活跃的 `clash-proxy-traffic-collector`），`install.sh` 对应 `CPROXY_INSTALL_SYSTEM_COMMANDS=legacy`——防止将来重跑把已停用的入口装回 PATH。顺带修掉 `--with-cproxy-alias` 会覆盖 pip 版 `/usr/local/bin/cproxy` 的隐患（已加保护并拒绝）。`AGENTS.md` 移除已作废的 "Installed Command Copy" 规则，并修正「legacy mihomo 以 `/root/clash_proxy` 为 `-d`」的过时描述——实测 `-d` 是 `~/.local/share/cproxy`
- cproxy 用户级 `cproxy.service` 接管代理（linger 已开启）；`cproxy-subscription.timer` 接管每日订阅更新（热重载应用新配置，不中断连接），`cproxy-refresh.timer` 定期重渲染；流量采集 timer（系统级）继续调用 `cproxy traffic collect`
- **2026-10-17 执行退役阶段 3（仓库侧）**：`proxy.sh`、`update_config.sh`、legacy helper 脚本（6 个）、legacy systemd 单元（10 个）、`scripts/install-system-commands.sh` 及其 19 个测试全部从仓库删除；两个安装脚本的 `--with-legacy` 分支一并移除。**系统侧同日清完**：6 个 legacy 单元、三个 PATH wrapper、`/usr/local/lib/clash-proxy/` payload、`/etc/default/clash-proxy-command*`、`/etc/logrotate.d/clash_proxy` 及其 cron 行全部删除（回滚路径 `/root/legacy-system-backup-20261017.tar.gz`）；保留活跃的 `clash-proxy-traffic-collector.{service,timer}` 与 `/etc/logrotate.d/cproxy`
- 退役条件与分阶段步骤见 [proxy.sh 退役计划](docs/plans/2026-07-18-proxy-sh-retirement.md)

## 最近里程碑

- 2027-01 **全栈审计深度整改与模块化拆分**：完成 `ChinaMax` `,no-resolve` 修复（移除 `DOMAIN-KEYWORD,stripe`）、`clash-verge-script.js` 与 `runtime.py` 全面对齐、Verge 局部脚本保护与 `verge-dir` 持久化、`why.py` 性能与语义修复、安全与并发加固（CGNAT/非规范 IPv4/provider 净化/H2 写锁与空闲超时/统计回滚/AB-BA 死锁消除）、4 个大文件拆分（`cli_tables.py`/`cli_render_status.py`/`ai_watch_logs.py`/`ai_watch_conn.py`/`h2_ws.py`/`h2_bridge.py`/`verge_script.py`）、TUI `AI-CLAUDE` 对齐、13 条 CLI `--json` 补齐、`[keepalive]` 可选依赖拆分及文档/CI/换行规范化

- 2026-11-29 **v1.2.0 全面审计与收口**：修复 P0 安全与路由缺陷（Verge JS 模板单次行锚定替换防注入、`profiles.yaml` 路径穿越拦截、`SUBSCRIPTION_STRIP_KEYS` 扩充与重定向 SSRF 防护、`:7895` `CONNECT` 白名单 + CA `NameConstraints`、修正 `AI-CLAUDE`/下载直连/局域网 CIDR 与 `PROCESS-NAME` 规则顺序、`clash-verge-script.js` 补回 `GEOIP,CN,DIRECT,no-resolve` 与 `proxy-providers` 早返回保护）；新增 `ai_registry.py` 补齐 `AI-CLAUDE` 全命令链路；加固 `h2_keepalive.py` 与跨进程文件锁/SQLite 事务；实现 Windows 原生交互选择器、`ctypes` 进程指标与全绿 Windows pytest；实现 `APIBackend` Keep-Alive 连接池并拆分 `ai_prefer.py`/`telemetry.py`/`cli_commands.py`/`h2_certs.py`/`ai_watch_proc.py`；清理 4 个冗余依赖与死代码，将 `ChinaMax.yml` 打包进 wheel；CI 升级为 Python 3.11–3.13 + Windows 矩阵 + Node.js 单测 + Ruff `E/F/W/I/B/UP` + systemd/GA 验签加固

- 2026-11-22 安全与运维加固：修复 bash/zsh 补全脚本 `<Tab>` 候选命令注入风险（改用 `mapfile -t` 与 `printf '%q'` 转义）；扩展 `redaction.py` 敏感键、认证头、URL 用户信息与路径 Token 脱敏；修复 `security-check` 对 `external-controller`/`external-controller-tls` 独立环回校验、空主机/`*`、`secret-file` 权限、路径遍历与 `allow-lan` 校验；所有含凭据落盘与支持包统一使用 `0o600` 原子写入；`notify`/`bundle` 禁用 302 重定向并强制 HTTP(S) URL 与自定义规则白名单校验；GA 构建脚本仅打包 git 已追踪文件并做 SHA256 双重强校验；补齐 Windows/Linux 脚本、systemd oneshot 沙箱隔离与 CI 守卫

- 2026-10-15 **发布 v1.1.0**（tag `v1.1.0`；GA 产物 `dist/ga/cproxy-1.1.0-source.tar.gz` 已构建并通过 `verify-ga-artifacts.sh`；生产按系统级非 editable 重装，`cproxy --version` 报 1.1.0）：把 1.0.0 以来的累积内容归档为 1.1.0——Gemini 单独分流（`AI-GEMINI`）、配置快照阶梯管理与交互式回滚、TUI 中文化与 80 列布局、CLI 入口/错误路径重做、`doctor` 与 `--json` 信封、TUI 中文化等。本版另修一处**刷新订阅后代理静默宕机**：机场订阅会给出同名不同 server 的节点（实测 CyberGuard 的 `🇯🇵日本 01 | 1X | 推荐` 为两条），mihomo 遇重名直接以 `duplicate name` fatal 退出，而进程解析失败发生在 `start()` 那个仅 `sleep(0.1)` 的存活检测窗口**之后**（实测约 156ms），于是 `cproxy refresh` 回报「已重启应用新配置」时代理其实已经挂掉。现为三层防护：合并订阅时 `_dedupe_proxy_names` 对重名追加 `#k` 后缀并按出现顺序同步组引用（新名避让订阅里已存在的同名节点）、重启分支后校验内核是否真正就绪、失败回滚上一版 runtime 快照并重启。新增 `ai-gemini-prefer` 配置：把实测更稳的节点钉为 `AI-GEMINI`（fallback 组）首选出口——fallback 无法用 `cproxy switch` 手动指定，此前只能受 render 的硬编码排序支配（1X 恒在 IEPL 前）

- 2026-09-20 体验与可恢复性收口：TUI 全面中文化并适配 80 列布局，耗时 API 操作移出 UI 主线程；配置编辑增加 YAML 校验、快照、原子写入与危险操作二次确认，代理环境页明确父 shell 边界并支持带备份的 rc 写入/移除；订阅页脱离 legacy 导入器，原生支持主订阅、附加订阅与挂载目标。CLI 新增 `doctor`、统一 `--json` 信封和可直接传订阅的 bootstrap；安装默认带 TUI 且 clean-host root 路径先补齐依赖，默认不再生成 legacy 日志轮转配置
- 2026-09-20 `cproxy switch`：修画面残留与返回上一级；并去掉切组卡顿（config.yaml 重复 YAML 解析 + 多次 `/proxies`），选组/切节点应接近即时
- 2026-09-15 CLI 入口与错误路径重做：`cproxy` 无参数运行不再静默退出（此前 exit 0 且零输出），改为按功能分组的命令清单；顶层 `--help` 从 49 行平铺收敛为分组清单，`usage:` 行不再把 34 个命令名罗列两遍；命令摘要与参数描述统一为中文（此前摘要全英文、`probe-stable-node` 的 8 个参数无任何描述）；拼错命令给「您是不是想输入 X」建议（此前把全部命令名列一遍）；argparse 报错中文化、stderr 错误统一着色（整条包裹以免 ANSI 复位码插进按子串断言的文案）；`--raw` 的 15 处重复定义收敛为单一入口。新增 **shell 补全**（`cproxy completion bash|zsh [--install]`，候选来自隐藏命令 `__complete`，分组/节点名动态拉取且短超时兜底防卡 `<Tab>`）与 **`switch` 无参数时的交互式选择**（纯标准库，不依赖可选依赖 textual；非 TTY 降级为列候选 + 退 2）。新增 61 个测试
- 2026-09-11 `cproxy status` 面板产品化与退役 parity 补齐：`◆`/`▸` 区块（与 proxy.sh 视觉统一）、键值列东亚宽度对齐、长路径压缩；新增「按进程」流量归因（`--top`/`--no-process`），按链路拆分为 `代理↓/代理↑/直连↓/直连↑` 四列；补齐 `连接数/运行时间/内存/日志/配置时效` 五项 proxy.sh 面板指标（新增 `backend/runtime_metrics.py`，纯 `/proc` 只读）。功能对账表「启动/停止/重启/状态」行的"已有等价"结论此前与实际不符，已补齐并附核对依据。安装沿用系统级非 editable 路径（`pip install --force-reinstall --no-deps .`），**未**走 `install.sh` 的 `--user` 分支以免产生 ~/.local 跨副本遮蔽
- 2026-09-11 code review 修复（cproxy）：`--raw` 的 `TRAFFIC_AUDIT_PROCESS` 字段 `down`/`up` 改名 `total_down`/`total_up`（口径已改全量，复用旧名会让脚本静默算错）；直连判据改为「链路末端动作是 DIRECT」（原子串匹配受 LIKE 大小写不敏感影响，且会误判名字含 direct 的代理节点）；`实际配置` 行原为恒不触发的死代码，改为 `配置时效` + 内容指纹；`/proc` 读取加 `errors="replace"` 防 `UnicodeDecodeError` 穿透；`_traffic_bar` 零值行补定宽占位；`_shorten_path` 末段超宽补最终 clamp
- 2026-09-11 渲染规则加固：AI-MANUAL 覆盖扩展、注入规则前移防订阅遮蔽、有害订阅规则清理（裸 GEOIP/safebrowsing/cursor.sh）、大流量下载源直连；流量统计升级（对齐条形图报表、`traffic audit`、进程维度归因 with `find-process-mode: always`、status 今日流量摘要、30s 采集间隔）
- 2026-09-11 阶段 2 切换：cproxy 用户级服务接管生产，修正 `systemd-user/cproxy.service` PIDFile 与实现一致

- 2026-07-29 probe 修复（双方都不稳定时允许切换）、端口冲突防护（cproxy start 检测生产服务、订阅脚本预检用户级 cproxy.service）
- 2026-07-25 cproxy 功能同步完成：Japan 组、probe history、guard/incident/ai-connections、进程管理；ruff/mypy 接入、cli.py 拆分、测试隔离、功能对账表填写
- 2026-07-24 生产入口每日订阅更新 systemd timer（04:00 + 30min 随机延迟）
- 2026-07-18 仓库卫生与发布化：`Country.mmdb` 移出 git（安装时改为下载回退）、根目录个人配置清理、proxy.sh 退役计划、`cproxy start` 外来实例预检、`scripts/install-mihomo.sh`（版本固定 + sha256 校验）、`CPROXY_EDITABLE=0` 生产安装约定、版本升到 1.0.0 并新增 `CHANGELOG.md`、测试解除 `/root/clash_proxy` 硬编码且 CI 去掉 sudo 步骤、新增 `cproxy snapshots`/`rollback`（自动快照回滚）与 `cproxy refresh`（订阅更新→render→重启→探测切换一条龙）
- 2026-07-14 render 自动创建区域组、清理 dns fallback-filter geosite
- 2026-06-29 render 自动注入 external-controller / secret 默认值

## 下一步（按优先级）

1. ~~确认观察期（2026-09-11 ~ 2026-10-09）内 cproxy 链路无 P0/P1 事故~~ 已于 2026-10-17 确认：期内无 P0/P1，Gate 3 满足
2. ~~复跑 `docs/enterprise-tui/acceptance.md` 全部验收命令~~ 已于 2026-09-15 复跑：静态审计 0 failure、TUI 回归 39 passed、后端与运行时 22 passed、运维示例与安装 dry-run 6/6、GA 产物 build+verify 通过、本地 smoke 通过。**唯一未过项**是 `security-check --strict`（本机未配 `external-controller-tls`，返回 1）——acceptance.md 已将这类失败归类为「环境未达 GA 配置，不表示仓库测试失败」
3. ~~观察期满后执行阶段 3：删除仍保留作回滚对照的 legacy 文件与 PATH wrapper~~ 已于 2026-10-17 完成：**仓库侧**与**系统侧**均已清理（见上）

## 已知遗留项

- ~~`process.py` 的 systemd 引用指向已删的 legacy 服务名~~ **已于 2026-10-17 修正**。
  修正后：`SYSTEMD_SERVICE_NAME = "cproxy.service"`（真实生产单元是**用户级**
  `systemd-user/cproxy.service`），端口冲突提示与 `incident` 报告（`ops.py`）均改指用户级单元。
  - 同时移除了 `start()` 中原针对异构 legacy 单元的 `_production_service_active()` 拦截：
    因为 `cproxy.service` 就是 `cproxy` 自身（共享 `cproxy.pid`），若在 `start()` 查
    `systemctl --user is-active cproxy.service`，会导致 `cproxy restart` / `systemctl --user reload`
    在 `stop()` 杀掉 `mihomo` 后调 `start()` 时被 `active`/`reloading` 状态的单元自己拦死。
    同实例幂等现由 `is_running()` 负责，外来实例冲突由 `_ensure_no_foreign_instance()` 端口预检负责。
  - 刻意**没有**让 `restart()` 去调 `systemctl --user restart cproxy.service`：`restart()`
    本身就是该单元的 `ExecReload`（`systemctl --user reload` → `cproxy restart`），
    再回头调 systemd 会**自我递归**。整单元重启请直接用 `systemctl --user restart cproxy.service`。

## 发布

1. 更新 `pyproject.toml` 的 `version` 并在 `CHANGELOG.md` 记录变更
2. 提交后打 tag：`git tag -a vX.Y.Z -m "vX.Y.Z"`
3. 构建与校验 GA 产物：`scripts/build-ga-artifacts.sh` + `scripts/verify-ga-artifacts.sh`（版本号自动取 `git describe`，可用 `CPROXY_VERSION` 覆盖）
4. 生产环境按"生产/开发分离约定"重新安装

## 文档地图

- 安装与日常使用：[USAGE.md](USAGE.md)
- 故障排查：[TROUBLESHOOTING.md](TROUBLESHOOTING.md)
- GA 验收：[docs/enterprise-tui/acceptance.md](docs/enterprise-tui/acceptance.md)
- 历史设计：[docs/plans/](docs/plans/)（日期快照，只用于追溯）

## 仓库卫生约定

- 个人订阅/候选配置含凭据，不要放仓库根目录；可放 `.tmp/`（已 gitignore）
- 根目录 `/*.yaml` 默认被 gitignore（`config.example.yaml` 除外）
- GeoIP/GeoSite 数据文件（`Country.mmdb`、`GeoSite.dat`）不入库
- 运行中 mihomo 由 cproxy 启动，`-d` 为 `~/.local/share/cproxy`，**不**从仓库根目录读取地理数据；根目录的 `Country.mmdb` 现仅作 `install.sh` 的离线回退数据源（删除不影响运行中的代理）

## 生产/开发分离约定

`/root/clash_proxy` 同时是开发沙盒和生产运行目录，editable 安装会让未提交的
改动直接影响生产 `cproxy` 命令。约定如下：

- 生产安装一律使用干净的工作区 + `CPROXY_EDITABLE=0 ./scripts/install.sh`（非 editable）
- **root 下安装只落系统级副本**：`install.sh` 检测到 uid 0 后先补齐声明依赖，再用 `pip install --force-reinstall --no-deps` 把项目本体装到 `/usr/local`，不使用 pipx / `--user`。原因是 `cproxy.service` 硬编码 `/usr/local/bin/cproxy`，而 PATH 里 `~/.local/bin` 排在它前面——两份副本会让交互命令与 systemd 服务跑不同版本的代码
- 日常开发实验在另一个 clone 或 `git worktree` 里进行，不在生产目录直接改
- 生产目录只通过 `git pull`（或 checkout 固定 tag）+ 重新安装来变更
- 运行中 mihomo 由 cproxy 启动，`-d` 是 `~/.local/share/cproxy`，不再依赖仓库根目录（历史上 legacy mihomo 曾以 `/root/clash_proxy` 为 `-d`，该链路已停用）
