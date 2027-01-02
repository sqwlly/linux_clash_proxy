# cproxy Code Review 记录

更新日期：2027-01-02

## 结论

当前仓库已完全收敛到 Python 3.11+ `cproxy` CLI / Textual TUI（legacy `proxy.sh` 工作流已于 2026-10-17 退役并移除），并在 2026-11-29 完成第二轮全栈深度审计与全部整改（发布准备 `v1.2.0`）：

### 2027-01 全栈审计整改

- **路由/DNS/Verge 一致性**：`RULE-SET,ChinaMax,DIRECT,no-resolve` 与移除 `DOMAIN-KEYWORD,stripe`；修复 `_is_ai_conflict_rule`、`prefer` 非 IEPL 排序、浏览器排除、`block-google-clearcut`、Fake-IP `nameserver-policy` 清理与 `clash-verge-script.js` OpenAI hosts / `CUSTOM_RULES` / `MAX_AI_MULTIPLIER` / `ENABLE_GAME_DIRECT_RULES` 对齐；`verge.py` 保护局部 `option.script` 并持久化 `verge-dir`；`why.py` 补齐 `FINAL`、`GEOIP,LAN`/`CN`、行缓存解析与 `H2-KEEPALIVE` 出口链回溯。
- **安全与并发**：`security.py` 补齐 CGNAT / 非规范 IPv4 / CORS / 未认证 `allow-lan` / 权限校验；`refresh.py` provider 净化与失败回滚；`h2_keepalive.py` 空闲超时、写锁串行 `drain()`、统计回滚与证书热重载；`ai_watch.py` 消除 AB-BA 死锁。
- **模块拆分、TUI/CLI 与打包**：拆出 `cli_tables.py`、`cli_render_status.py`、`ai_watch_logs.py`、`ai_watch_conn.py`、`h2_ws.py`、`h2_bridge.py`、`verge_script.py`；TUI 补齐 `AI-CLAUDE` 与 `AUTO-BEST`；13 条 CLI 命令补齐 `--json`；`pyproject.toml` 拆出 `[keepalive]` / `[all]` extra；统一 LF 与归档 `docs/enterprise-tui/source-research-report.md`。

### 2026-11-29 全栈审计整改

- **安全与路由 P0 修复**：`verge.py` 改用单次行锚定正则替换与 U+2028/U+2029 转义根除 JS 模板多轮注入，并封堵 `profiles.yaml` 路径穿越；`refresh.py` 扩充 `SUBSCRIPTION_STRIP_KEYS` 并拦截订阅重定向 SSRF；`bundle.py` 导入禁止本地/私网 webhook；`h2_keepalive.py` 对非白名单主机/非 443 端口返回 `403 Forbidden`，并为本地 Root CA 施加 critical `NameConstraints`；修正 `AI-CLAUDE`/下载直连/局域网 CIDR 与 `PROCESS-NAME` 规则顺序，修复 `clash-verge-script.js` 丢失 `GEOIP,CN,DIRECT,no-resolve`、`isAiConflictRule` 未剥离 `,no-resolve` 及 `proxy-providers` 误变异问题。
- **`AI-CLAUDE` 全链路一致性**：新增 `src/cproxy/ai_registry.py` 单一注册表，修复 `ai-use claude`/`shadow-probe claude` 默认分组及 `flush`/`completion`/`traffic`/`bundle`/`prompt`/`refresh`/`output` 中的全部遗漏。
- **高并发与 `h2_keepalive` 稳定性**：跨平台内核级建议锁 `config.advisory_file_lock`（`flock`/`msvcrt.locking`）替代不安全锁与无锁写入；`traffic.py` 采用 `BEGIN IMMEDIATE` 事务与 `MAX()` 去重；`h2_keepalive.py` 补齐空闲超时、并发上限、ALPN 失配 `GOAWAY`、H1→H2 流控无死锁 drain 与 CRLF 响应头清洗；`prefer-sync` 改为先登记后切流并持锁增量合并；`verge daemon` 补齐单实例锁与异常自愈。
- **架构解耦、连接池与 Windows 跨平台**：`APIBackend` 实现线程安全 HTTP/1.1 Keep-Alive 连接池、控制器配置缓存与 `external-controller-pipe` fail-closed；拆分 `ai_prefer.py`/`telemetry.py`/`cli_commands.py`/`h2_certs.py`/`ai_watch_proc.py`，消除核心模块对 `verge.py` 的反向依赖并大幅降低 `cli.py:run()` 复杂度；实现 Windows `msvcrt` 交互选择器、`ctypes` 进程指标与全绿 Windows pytest；移除 4 个冗余依赖与死代码，将 `ChinaMax.yml` 迁入 wheel 包数据，消除 `clash-verge-script.js` 双份副本；CI 升级为 Python 3.11–3.13 + Windows 矩阵 + Node.js 单测 + Ruff `E/F/W/I/B/UP` + systemd/GA tar 遍历验签加固。

### 2026-11-22 安全与运维加固基线

- **Shell 补全防命令注入（P0）**：`cproxy.bash` 改用 `mapfile -t` 零展开读取候选并以 `printf '%q'` 转义含空白/元字符候选，彻底消除 `compgen -W` 二次求值 RCE；`_cproxy` 补齐 `"${words[@]}"` 与 `"${candidates[@]}"` 引号。
- **凭据脱敏与私密落盘（P0）**：扩展 `redaction.py` 覆盖 `uuid`/`private-key`/`psk`/`auth`/`api-key`/`cookie`/`webhook`/`short-id`、带前缀赋值与引号值、`Authorization: Bearer|Basic|Token`、URL userinfo 及 Telegram/Webhook/订阅路径 Token；`support.py`、`notify.py`、`bundle.py`、`install.py`、`audit.py` 统一采用 `0o600` 原子写（或 `O_CREAT` `0o600`），`support.py` 改用 `deque` 流式读尾并容错损坏 YAML。
- **控制器安全校验加固（P0）**：`security.py` 独立校验 `external-controller` 与 `external-controller-tls`，拦截空主机/`:9090`/`*`、宽松 `secret-file` 权限、`secret-systemd-credential` 路径遍历、`external-controller-pipe`、`allow-lan` 通配绑定与无条件告警内联 `secret`。
- **SSRF 与脱敏导入防护（P1）**：`notify.py` 禁用 HTTP 302 重定向并校验 `http/https` + 非空主机名；`bundle.py` 递归识别嵌套 `[REDACTED]`/`?...` 哨兵以保护现有订阅不被覆盖，并按 `RULE_TYPE_ALIASES` 白名单与非法字符校验导入规则。
- **GA 产物与安装/运维脚本加固（P1/P2）**：`build-ga-artifacts.sh` 仅打包已追踪文件并通过 Python 生成 `provenance.json`；`verify-ga-artifacts.sh` 校验归档无路径穿越且实测 SHA-256 与 `provenance.json`、`SHA256SUMS` 三方一致；`install.sh`、`install-mihomo.sh`、`install-verge-task.ps1`、`setup-windows-verge.bat`、systemd oneshot 单元及 CI 工作流完成同步加固。

## 历史记录归档（2026-04-09）

早期基于 `proxy.sh` 与系统级 `clash-proxy.service` 的初版评审问题（旧实例接管、PID 识别、`.service` 后缀兼容、环境模板保护）已全部在 `cproxy` 架构与 `systemd-user/*` 辅助脚本中原生解决，原 legacy 脚本与对应测试已随 2026-10-17 阶段 3 退役删除（详见 [STATUS.md](STATUS.md) 与 [docs/plans/2026-07-18-proxy-sh-retirement.md](docs/plans/2026-07-18-proxy-sh-retirement.md)）。

## 建议的例行检查

更新配置、升级依赖或发布前，可执行：

```bash
ruff check src/ tests/
mypy src/
./scripts/test.sh -q
for s in tests/*.sh; do bash "$s"; done
bash scripts/audit-enterprise-tui.sh
cproxy security-check
cproxy doctor
systemctl --user status cproxy.service --no-pager -l
```
