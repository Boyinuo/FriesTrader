# FriesTrader · Codex + Bybit

使用 [Codex CLI](https://developers.openai.com/codex/noninteractive) 和
[bybit-exchange/trading-mcp](https://github.com/bybit-exchange/trading-mcp)
研究 Bybit **现货（`spot`）和 USDT 永续合约（`linear`）**。永续合约涵盖加密货币、美股和商品。相同代码的现货和永续会分开校验。除永续专用的 `paper` 和默认列出两个市场的 `watchlist` 外，未指定市场时使用现货。

**默认使用 Bybit Demo 模拟盘，`auto` 默认只预览，不下单。** `auto --submit demo` 使用虚拟资金，`auto --submit mainnet` 使用真实资金，均须单独配置并启用。公开行情、研究和回测无需密钥。A、B 保持 `dry_run`，独立于自动交易。

| 市场 | 公开行情示例 | Bybit 类别 |
| --- | --- | --- |
| 加密货币现货 | `python friestrader.py quote --market spot --symbols BTCUSDT` | `spot` |
| USDT 永续 | `python friestrader.py quote --market linear --symbols ETHUSDT ANTUSDT CLUSDT XAUUSDT` | `linear` |

运行 `python friestrader.py init` 初始化或升级。运行 `python friestrader.py auto --market linear` 可按永续配置预览订单。行情命令 `quote` 和余额命令 `balance` 默认选用 `demo`，可加 `--network mainnet`。研究、`paper` 和在线回测沿用主网公开行情。`demo` 子命令和 `backtest --demo` 仍是离线示例，不连接 Bybit 模拟账户。**持有 ANTUSDT 永续合约不代表持有 ANT 股票。**

在根目录的 [本地配置](#本地配置) `config.json` 中分别设置 `spot` 和 `linear`。运行 `python friestrader.py watchlist` 可离线查看各市场的自选、实际白名单和开关。`auto.symbols` 为 `[]` 时跟随同一市场 `risk_rules.universe.symbols` 的全部自选，非空数组则只允许指定标的。暂停自动交易请设置该市场的 `auto.enabled` 为 `false`。

终端使用简体中文，默认给标签和关键数值上色。`自选` 为亮青色，`自动交易白名单` 为亮黄色。可用余额和盈利用绿色，钱包余额与订单金额用黄色，账户总权益与价格用青色，冻结金额与数量用紫色，借款与亏损用红色。余额表里的零值和缺失值用灰色区分，缺失值显示为 `—`。买入和做多用绿色，卖出和做空用红色。

重定向到文件或管道时默认输出纯文本。PowerShell 中可用 `$env:NO_COLOR = "1"` 关闭颜色，用 `Remove-Item Env:NO_COLOR` 恢复自动检测。需要强制显示颜色时，可在未设置 `NO_COLOR` 的情况下使用 `$env:FORCE_COLOR = "1"`。JSON、CSV、账本和 MCP 通信保留原字段与枚举，不写入终端颜色。

| 想做什么 | 命令 | 需要交易密钥 |
| --- | --- | --- |
| 只生成或查看今天的美股收盘日报 | `python friestrader.py report` | 否 |
| 复核增强永续信号和美股筛选结果 | `python friestrader.py paper --market linear` | 否 |
| 离线体验增强永续策略 | `python friestrader.py backtest --market linear --strategy enhanced --demo` | 否 |
| 离线体验日线回测与中文报告 | `python friestrader.py backtest --demo` | 否 |
| 用 Bybit 主网公开日线回测 | `python friestrader.py backtest --start 2025-01-01 --end 2025-12-31 --symbols BTCUSDT ETHUSDT` | 否 |
| 预览今天的日线策略 | 先运行 `python friestrader.py init`，再运行 `python friestrader.py auto` | 否 |
| 只读检查模拟盘永续持仓、挂单与杠杆 | `python friestrader.py auto --market linear --check-positions demo` | 是 |
| 批量同步白名单内空仓合约的模拟盘杠杆 | `python friestrader.py auto --market linear --sync-leverage demo`（会修改模拟账户设置，不下单） | 是 |
| 持续运行 Demo 模拟交易 | `python friestrader.py auto --market linear --submit demo --continuous`（现货将 `linear` 换成 `spot`） | 是 |
| Demo 模拟下单、主网实盘或核对未决订单 | 见[现货交易指南](docs/TRADING.md#自动下单)和[永续合约指南](docs/PERPETUALS.md) | 是 |

`--continuous` 仅支持 `--submit demo`，与 `--daily` 互斥。启动后立即检查，随后每 5 分钟用已收盘日线和最新价格复查，满足条件会提交模拟订单。按 Ctrl+C 停止，不会自动平仓。轮询无法保证止损成交。

现货用法见[历史回测和自动下单指南](docs/TRADING.md)。增强策略、退出限额及回测对照见[永续合约使用指南](docs/PERPETUALS.md)。历史回测无需 Codex 或 MCP。

## 美股收盘日报

运行 `python friestrader.py report` 只生成日报。若希望程序在没有交易任务时也每天更新，运行 `python friestrader.py report --daily` 并保持前台进程运行。启动时先检查当前批次，此后每天北京时间 08:00 开始生成，不安装系统定时任务。使用 `auto --daily` 或 Demo `--continuous` 时程序会在跨日时自行启动日报，无需另开日报进程。

- 现货和永续的 A、B、`paper` 及 `auto`（预览、Demo、主网）共享 `.friestrader/us-close/YYYY-MM-DD.json` 和同名 Markdown。每个 UTC 自然日对应一个北京时间 08:00 批次。08:00 前复用上一批次。报告标题另列最近已结束的美东交易日，按 [NYSE 交易日历](https://www.nyse.com/trade/hours-calendars) 校验 2025–2028 年。离线示例、回测、查询、对账和杠杆同步跳过日报。
- 首次运行通过 [Codex CLI](https://developers.openai.com/codex/noninteractive/) 联网，约消耗一次研究任务的模型用量。使用[中文模板](templates/prompts/US_CLOSE_PROMPT.md)和永续自选代码，不传账户、持仓、密钥或订单。A、B 原有的研究和复核调用另计。程序在临时目录禁用命令、插件、应用与用户配置，校验 16 节、日期、来源链接格式、风险等级和分值。链接内容和分析结论仍需人工核实。
- 有持仓时，持续模拟会先检查风险。看到“日报生成中”时，相关美股暂缓新开仓，下一轮会重新检查缓存。若生成失败，`.friestrader/us-close/YYYY-MM-DD.error.txt` 记录脱敏错误，五分钟轮询不会反复调用模型。用 `python friestrader.py report --retry` 显式重试失败的批次。已有有效 JSON 时即使加此参数也不会重新调用。当天新增的股票若不在日报中，等下一批次再筛选。
- **日报只能限制美股永续新仓、调整候选顺序。** 市场或个股高风险、日报不可用或缺少对应个股来源时，暂停相关美股开仓。技术方向、仓位、杠杆、白名单和退出由程序控制。加密货币和商品不使用股票评分。现货只触发共享日报，不等待美股分析。
- 永续增强策略的技术分、日报倾向分和[综合分](docs/PERPETUALS.md)均为 −100 至 +100。Codex 根据公开证据直接给出整数倾向分。综合分默认按**技术 70%、日报倾向 30%**计算，可调整 `linear.risk_rules.strategy.factors.report_weight_pct`。技术方向为观望时，日报不能触发开仓。
- 新日报的 JSON 含 `bias_scale: 100`。若遇到旧版十分制缓存，程序保留原件并暂停相关美股新仓。运行 `python friestrader.py report --retry` 可按新分制重新评估，成功后替换当天的 JSON 和 Markdown。当天已有有效百分制日报时仍直接复用。

## 快速开始

在项目根目录执行。Python 3.10+ 即可运行离线演示，无需安装第三方 Python 包。

```powershell
python friestrader.py demo
```

使用 MCP 需要 Node.js 20.6+ 和 pnpm。建议使用支持系统环境代理的 Node.js 24。执行 A、B 和生成日报还需要 [Codex CLI](https://developers.openai.com/codex/cli)。如果本机没有登录 Codex，请先执行 `codex login`。CLI 使用本机 Codex 授权并消耗模型用量。

```powershell
pnpm install --frozen-lockfile --ignore-scripts
python friestrader.py init
python friestrader.py config
python friestrader.py check
python friestrader.py probe
```

- `init` 在项目根目录创建私有的 `config.json`。首次升级会导入原有设置，详见[本地配置](#本地配置)。
- `config` 在本地校验配置并显示脱敏摘要，不联网、不输出密钥。修改配置后可单独运行此命令。
- `check` 显示实际使用的 Codex CLI 路径，检查本地配置、模拟账户、Codex 登录和 MCP 工具清单。不传命令时默认执行此项。
- `probe` 直接启动上游 MCP 服务，检查工具并读取一条 BTCUSDT 公开行情，无需登录 Codex。只核对工具可使用 `node scripts/probe_bybit.mjs --list`。上游服务启动时可能访问其版本和完整性清单。

完成检查后，分别运行两阶段。先核对 A 的结果，再运行 B。

```powershell
python friestrader.py a
Get-Content -LiteralPath .friestrader/pending_proposals.jsonl -Encoding UTF8
python friestrader.py b
Get-Content -LiteralPath .friestrader/trade_log_recent.md -Encoding UTF8
```

两个命令分别启动一次只读 `codex exec` 会话。启动器通过标准输入传递任务书，校验返回的 JSON，再由 Python 写入结果。
运行中终端可能只显示阶段标题。失败时检查命令退出码和提示，旧提案可能仍在，运行 B 前请核对提案日期。
如需定时运行 A、B，可用系统任务计划程序分别执行这两条命令，工作目录指向同一份本地副本。A、B 不会自行创建计划任务。每个时段只运行一份，避免重复处理。独立的日线交易进程支持 `--daily`。

## 本地配置

运行 `python friestrader.py init` 后，**只编辑根目录的 `config.json`**，保留 `"version": 1`。下表中的点号表示 JSON 层级，例如 `spot.auto` 指 `spot` 对象中的 `auto`。修改前先停止相关任务，保存后运行 `python friestrader.py config` 核对，再重新启动。

用 VS Code 打开项目文件夹后，编辑 `config.json` 时可离线查看[字段说明](templates/config.schema.json)、补全选项和常见取值错误。跨字段约束请用 `python friestrader.py config` 检查。

| 配置位置 | 用途 |
| --- | --- |
| `credentials` | 按环境、权限分开的 Bybit 凭据。只用公开行情和回测时，保留环境声明，密钥和私钥路径留空 |
| `spot.risk_rules`、`linear.risk_rules` | 自选、风控和策略参数。详见[现货规则](docs/TRADING.md#共用的日线规则)和[永续因子](docs/PERPETUALS.md#4-自动交易的决策规则) |
| `spot.paper_account`、`linear.paper_account` | 手动维护的模拟余额与持仓 |
| `spot.auto`、`linear.auto` | 各市场的网络、白名单、额度和下单开关。新安装默认使用 Demo 并关闭提交 |
| `backtest` | 初始资金 `cash`、手续费 `fee_bps`、滑点 `slippage_bps` 和永续回测杠杆 `leverage`。显式命令行参数优先 |

**升级旧版本。** 首次生成 `config.json` 时，程序从根目录 `.env*` 凭据文件和 `.friestrader/` 下的现货、永续配置导入本地设置，保留原文件。旧测试网配置迁移至 Demo 时关闭下单，旧账本留在原处。已有 `config.json` 时再次运行 `init` 不会重复导入。只有同时缺少 `config.json` 和 `.friestrader/config.required` 的旧安装才沿用旧路径。迁移后请保留标记文件，若配置丢失请从自己的备份恢复。

**`config.json` 可能含有明文密钥和模拟持仓。** 仅在本机保存，限制访问权限。不要上传、提交到 Git、粘贴到聊天或写入日志。原凭据文件和备份也应妥善保管。`templates/` 下的示例只提供初始值，切勿填入真实凭据。

### 配置 Bybit 凭据（可选）

**只看行情、运行 `paper` 或预览 `auto` 时不需要密钥。** 需要连接模拟账户时，请先在 Bybit 主站切换到「模拟交易」，在该账户内创建专用 API Key，详见 [Bybit Demo API 文档](https://bybit-exchange.github.io/docs/v5/demo)。只查余额时，仅填写对应环境的 `readonly`。

| 用途 | Demo 模拟盘（默认） | 主网 |
| --- | --- | --- |
| 只读余额 | `credentials.demo.readonly` | `credentials.mainnet.readonly` |
| 交易、对账 | `credentials.demo.trading` | `credentials.mainnet.trading` |
| 每组的 `BYBIT_NETWORK` | `"demo"` | `"mainnet"` |

两个环境的密钥和账本独立，缺少凭据不会自动切换环境。保留每组对应的 `BYBIT_NETWORK`，凭据只填入同一组内的字段。

### 自行生成的 RSA 密钥

Bybit 创建页显示「您的公钥」时，按[官方 RSA 说明](https://www.bybit.com/zh-MY/help-center/article/How-to-Create-an-RSA-Key-on-Bybit)在本机生成一对密钥。已有这对文件时直接使用，避免覆盖。下例假设文件存放在项目根目录下权限受限的 `.secrets/` 中。

1. 打开 `.secrets/bybit_public.pem`，把从 `-----BEGIN PUBLIC KEY-----` 到 `-----END PUBLIC KEY-----` 的全部内容粘贴到「您的公钥」。建议选择只读权限。
2. 私钥 `.secrets/bybit_private.pem` 只保存在本机。MCP 使用未加密的 RSA 私钥 PEM 文件，项目要求至少 2048 位。请限制文件和目录的访问权限。
3. 创建成功后把 Bybit 返回的 API Key 填入 `BYBIT_API_KEY`，保持 `BYBIT_API_SECRET` 为空。私钥路径可用绝对路径或相对项目根目录的路径。以下是 `credentials.mainnet.readonly` 的示例，API Key 留空。

```json
{
  "BYBIT_NETWORK": "mainnet",
  "BYBIT_API_KEY": "",
  "BYBIT_API_SECRET": "",
  "BYBIT_API_PRIVATE_KEY_PATH": ".secrets/bybit_private.pem"
}
```

- 只配置了私钥路径时，`check` 会提示 `RSA 私钥已就绪，待填写 BYBIT_API_KEY`。公开行情仍然可用，MCP 此时不会收到私钥路径。
- 若使用 Bybit 系统生成的 HMAC 密钥，填写 `BYBIT_API_KEY` 和 `BYBIT_API_SECRET`，清空 `BYBIT_API_PRIVATE_KEY_PATH`。两种签名方式互斥。详见 [Bybit MCP 配置](https://github.com/bybit-exchange/trading-mcp#configuration-reference)。
- JSON 字符串使用双引号。Windows 文件路径可使用正斜线 `/`。Demo 凭据保留 `"BYBIT_NETWORK": "demo"`，密钥与私钥路径均使用模拟账户对应的值。
- 保存后下一次启动生效。运行 `python friestrader.py check` 可查看网络、密钥配置和本地私钥可读性。`check` 和 `probe` 都不会向 Bybit 验证凭证或查询私人账户。

[余额入口](scripts/bybit_mcp.mjs) 按环境选择只读凭据，不继承系统中的 `BYBIT_*`。Codex 和公开行情工具不接收密钥。

## 查询 Bybit 账户余额

配置好只读 API Key 后，在项目目录运行以下命令。查询无需启动 Codex，也不要求事先运行 A 或 B。

```powershell
# 默认查询模拟盘，也可显式加 --network demo
python friestrader.py balance

# 查询主网账户
python friestrader.py balance --network mainnet
```

首行显示 `[Demo 模拟盘]` 或 `[主网]`。使用子账户密钥时，只返回该子账户的余额。结果仅在终端显示，不写入日志或本地模拟账户。

| 要看的数字 | 含义 |
| --- | --- |
| 现货买入可用 | 以 BTCUSDT 买入方向查询的 USDT 可用额度，排除可借资金。其他交易对的额度可能不同 |
| USDT 钱包余额、现货挂单冻结 | 统一交易账户里的 USDT 钱包数量，以及因现货挂单被冻结的数量 |
| 账户总权益、账户可用余额 | 统一交易账户的 USD 计价权益与账户级可用金额。逐仓模式下部分字段可能为空 |
| 永续及期货未实现盈亏 | 交易所返回的合约盈亏，单位为 USD。现货成本盈亏需另有成本数据 |
| 各币种与资金账户 | 统一交易账户按币种列出余额、冻结、借款与美元估值。资金账户单列钱包及可划转数量，未计入统一账户权益 |

Demo 通过 `api-demo.bybit.com` 只读查询[统一账户钱包](https://bybit-exchange.github.io/docs/v5/account/wallet-balance)，不查询资金账户和现货可买额度。主网通过 MCP 查询钱包、[现货额度](https://bybit-exchange.github.io/docs/v5/order/spot-borrow-quota)和[资金账户](https://bybit-exchange.github.io/docs/v5/asset/balance/all-balance)。缺失值显示为「—」。错误码 `10005` 表示权限不足，请核对对应账户的读取权限。

## 修改现货模拟账户与风控配置

在 `config.json` 中编辑 `spot` 下的设置。[风控模板](templates/risk_rules.json)和[模拟账户模板](templates/paper_account.json)提供初始值。研究任务会使用风控参数和模拟快照，这两部分不要填写密钥、交易账号或访问令牌。

| 配置项或输出路径 | 内容与用途 |
| --- | --- |
| `spot.risk_rules` | `universe.symbols` 默认为 BTCUSDT、ETHUSDT。使用 Bybit 的大写交易对代码，无斜线。仅接受 `dry_run`、`spot`、`USDT` |
| `spot.paper_account` | 现金、净入金、当日及当周已实现盈亏和持仓。均为自行提供的模拟值，金额单位是 USDT |
| `.friestrader/pending_proposals.jsonl` | 最近一次成功筛选的记录、提案及汇总。每次成功后覆盖 |
| `.friestrader/history/` | A 阶段的历史快照，用于追查持仓的前次研究结论 |
| `.friestrader/trade_log.jsonl` | B 阶段的风险判断、模拟预览与周期摘要。每轮追加 |
| `.friestrader/trade_log_recent.md` | B 阶段的最近一轮中文摘要 |

如需测试已有持仓，可将 `spot.paper_account` 设为以下**虚构示例**。请自行保持现金、成本、持仓与损益一致。跨日、跨周时按需要更新已实现盈亏。

```json
{
  "cash_usdt": 940,
  "net_deposits_usdt": 1000,
  "daily_realized_usdt": 0,
  "weekly_realized_usdt": 0,
  "positions": {
    "BTCUSDT": {"quantity": 0.001, "average_cost": 60000, "entry_date": "2026-07-09"}
  }
}
```

## 现货 AI 研究与模拟预览流程

1. [Phase A](templates/prompts/PHASE_A_TASK.md) 合并自选交易对与模拟持仓，检查交易状态、24 小时成交额和均线。根据 60 日涨跌、放量或距 52 周高低点的距离筛选需要研究的标的。持仓始终纳入。Codex 可检索公开新闻，给出方向、信心、风险和失效条件，并保存研究时价格。
2. [Phase B](templates/prompts/PHASE_B_TASK.md) 按 UTC 自然日计算，周末同样处理。先检查止损、止盈、减仓和主动退出，再检查损失限额、价差和均线偏离。缺提案时仍检查已有持仓。相同交易对和提案日期用于识别已处理的决策。
3. [风险脚本](scripts/) 计算止损、止盈、减仓、买入条件、损失限额、排序和仓位。高、中、低信心对应的默认目标为 20%、12%、6%，定义在 B 的第 7 步。沿用的 `*_usd` 参数和 `dollar_amount` 均按 USDT 输入。通过仓位检查的新仓占用本轮分配的名额。卖出预览不会释放现金。
4. [本地预览](scripts/spot_preview.py) 使用报价和 [Bybit 交易对规格](https://bybit-exchange.github.io/docs/v5/market/instrument) 检查价格步长、数量精度、最低金额和市价单最大数量。用十进制向下取整，忽略手续费、滑点和成交深度。参见[合成日志](templates/trade_log_template.jsonl)。

### 工具和权限

项目将上游 npm 包 `bybit-official-trading-server` 固定在 `2.2.1`，通过 stdio 启动。启动器按次传入 [Codex MCP 配置](https://developers.openai.com/codex/mcp)，不改全局配置。Codex 只开放 `getServerTime`、`getInstrumentsInfo`、`getTickers`、`getMarketKline`、`getOrderbook`。会话不继承 `BYBIT_*` 环境变量。A、B 和 `probe` 均以公开模式启动上游服务，不向它传递密钥。A 可使用公开网页搜索，B 关闭网页搜索。
Codex 会处理任务输入和模拟快照，文件虽保存在本机，模型推理和公开行情查询仍需联网。没有独立于模型的完整交易决策引擎，务必核对数据与日志。

### 故障排查

- **Windows 终端找不到 Codex CLI**。项目先查找当前终端的 `PATH`，找不到时会在 VS Code 的 OpenAI 扩展和 Codex 桌面应用安装目录中选择最近更新的 `codex.exe`。`check`、`a`、`b` 共用这套查找逻辑。如果需要指定版本，可在当前 PowerShell 中设置 `$env:FRIESTRADER_CODEX_EXE = 'C:\实际目录\codex.exe'`，该设置优先于 `PATH`，无需写进 `config.json`。
- **出现 `已配置 RSA（仅检查本地配置）`** 表示私钥可以在本地读取。此时仍要检查后续的 Codex 登录结果。看到 `本地检查通过` 即表示本地检查通过。
- **工具正常但行情超时**：检查当前网络对 Bybit 的可用性。如果网络要求代理，使用支持环境代理的 Node.js，确认现有 `HTTPS_PROXY` 和 `NO_PROXY` 配置。不要为解决公开数据问题添加 API 密钥。
- **Windows 上能查询行情但无法读取配置**：请按 [Codex Windows 沙箱说明](https://developers.openai.com/codex/windows/) 完成沙箱初始化。启动器为当前进程指定 `windows.sandbox="elevated"` 的隔离实现，命令权限仍为只读。不要关闭沙箱。
- **提示版本过期**：上游会检查版本和完整性。核对[上游发行包](https://github.com/bybit-exchange/trading-mcp/blob/main/package.json)，更新精确版本和锁文件，再次运行 `probe`。不要绕过完整性检查。
- **运行锁存在**：先核对 `.friestrader/running.lock` 内的进程号，确认没有任务运行后再清除异常退出遗留的锁。
- **切换旧版本**：原股票平台的配置和成交记录不兼容。请保留原始备份并使用全新的本地状态目录，避免把真实交易记录当作模拟输入。

## 项目目录与本地验证

| 位置 | 用途 |
|---|---|
| [friestrader.py](friestrader.py) | 命令行入口，所有命令在项目根目录运行 |
| [docs/](docs/) | 现货与永续交易指南 |
| [templates/](templates/) | 凭据示例、默认配置和模拟日志样例 |
| [templates/prompts/](templates/prompts/) | 现货 A、B 阶段任务书和美股收盘日报提示词 |
| [scripts/](scripts/)、[examples/](examples/)、[tests/](tests/) | 功能模块、离线示例和自动化测试 |
| `config.json`、`.secrets/` | 本机私有配置和密钥文件，切勿上传 |
| `.friestrader/` | 账本、交易日志、美股日报、运行锁、`AUTO_STOP` 和配置迁移标记 |
| `.cache/python/` | 启动器和离线演示的 Python 字节码缓存，内部路径由 Python 生成 |
| `.test/logs/` | 按下方 PowerShell 命令保存的单元测试日志 |
| `.test/backtests/spot/`、`.test/backtests/linear/` | 按市场和 UTC 时间分组的回测报告、参数和 CSV 数据 |

`.cache/` 和 `.test/` 已加入 Git 忽略列表。测试源码保留在 `tests/`。之前的回测目录如已移到 `.test/backtests/`，请用新路径运行 `compare` 或指定 `--csv`。

```powershell
python -B -m unittest discover -s tests -v
python examples/offline.py --json
python friestrader.py backtest --demo
```

需要同时保留测试日志时，在项目根目录运行以下命令。每次运行都会使用新的文件名。

```powershell
New-Item -ItemType Directory -Path .test/logs -Force | Out-Null
$log = ".test/logs/unittest-$(Get-Date -Format 'yyyyMMdd-HHmmss-fff').log"
python -B -m unittest discover -s tests -v 2>&1 | ForEach-Object {
    if ($_ -is [string]) { $_ } else { $_.Exception.Message }
} | Tee-Object -FilePath $log
```

离线测试使用虚构行情、模拟的模型输出与隔离的交易接口，无需真实账户。`probe` 单独验证 MCP 公开行情，`auto` 可单独预览日线策略。
本项目基于 [FriesTrader](https://github.com/YizhiSong/FriesTrader)，沿用 [MIT License](LICENSE)。所列参数仅用于演示，不代表收益承诺。
