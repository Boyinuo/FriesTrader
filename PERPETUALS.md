# Bybit 永续合约使用指南

在项目根目录用 PowerShell 运行。行情、模拟和回测只需要 Python 3.10+。**加密货币、美股和商品永续统一使用 `--market linear`**，共用一份自选、模拟账户和交易限额。现货使用 `--market spot`，配置独立。

**永续合约是衍生品，开多不代表持有股票或实物商品。** 程序通过 Bybit V5 的 `category=linear` 查询[产品规格](https://bybit-exchange.github.io/docs/v5/market/instrument)，逐个核对交易状态、结算币、合约类型和分类。接受 `symbolType=stock` 且 `marketRegion=US` 的美股合约，以及 `symbolType=commodity` 的商品合约。加密永续要求空的 `symbolType` 且无地区或传统金融标记。填写交易所的完整代码，例如 AMD 对应 `AMDSTOCKUSDT`。不接受 ETF、反向或交割合约。

## 1. 先看行情和模拟订单

```powershell
python friestrader.py init
python friestrader.py quote --market spot --symbols BTCUSDT
python friestrader.py quote --market linear --symbols ETHUSDT BTCUSDT ANTUSDT CLUSDT XAGUSDT XAUUSDT
python friestrader.py paper --market linear
```

- `init` 补齐缺失文件，迁移旧测试网配置并关闭迁移后的下单开关。`quote` 默认查询 Demo，添加 `--network mainnet` 查询主网。永续行情包括买一、卖一、最新价、标记价、指数价、资金费率、数量步长和最低名义金额。资金费率 0.0001 表示本期 0.01%。
- `paper` 默认使用 `linear`。它并发读取自选和模拟持仓的主网公开行情，按同一份模拟账户计算开平仓数量，不连接私人账户、不写入成交。整个组合共用示例限额，单笔 100 USDT、每天 200 USDT、最多 4 笔、最大价差 25 个基点。要用自己的自动交易限额检查，请运行 `python friestrader.py auto --market linear`。
- `看多`、`看空`、`观望` 表示日线信号。通过风控后，程序另列 `开多`、`开空`、`平多` 或 `平空`，后面依次显示数量、限价和名义金额。平仓方向的订单只减仓，可能仅平掉部分仓位。
- `quote` 用 `—` 表示缺失报价。`买卖盘不全，跳过` 表示买一或卖一为空，程序不会跨环境补价。

## 2. 回测

```powershell
python friestrader.py backtest --market linear --demo
python friestrader.py backtest --market linear --symbols ETHUSDT ANTUSDT XAUUSDT --start 2026-12-01 --end 2026-12-18 --cash 10000 --leverage 2
```

日期取 UTC，含起止日，最晚到昨天。各合约分别预热 20 根完整日线。上市时间不足时改用已有的预热数据，满 20 根前该合约保持空仓。回测区间本身必须有连续的行情。报告写入 `.friestrader/linear/backtests/<时间>/report.html`，同目录包含日线、权益、成交、资金费及参数快照。

永续杠杆仅接受整数 1 至 3，默认为 1。在线回测使用主网[历史资金费率](https://bybit-exchange.github.io/docs/v5/market/history-fund-rate)，用当日开盘价估算金额。UTC 零点先结算旧仓，再进行开盘交易。离线 `--demo` 使用虚构数据。`--csv 文件路径` 接受 UTF-8 表头 `market,symbol,date,open,high,low,close,volume,turnover`，市场名必须匹配。两种离线方式均按零资金费处理，即使导入先前在线回测导出的日线，结果也可能不同。

**回测按逐仓估算风险，自动开仓仅支持统一账户的普通全仓模式。** 回测以名义金额的 0.5% 估算维持保证金，用日内最不利价格估算强平，无法还原真实标记价、风险档位、盘口或部分成交。回测不执行自动交易的单笔、单日限额和实时价差约束。全仓模式下，账户内的其他抵押品和持仓也会影响可用保证金与强平风险。策略分配金额不能隔离真实账户损失。

## 3. 配置自选列表并运行 Codex 研究

通过以下命令离线核对合并后的自选和自动交易白名单，无需访问账户。

```powershell
python friestrader.py watchlist --market linear
```

**只编辑 `.friestrader/linear/` 下的永续配置。** 全新安装的示例自选为 ETHUSDT 和 ANTUSDT。已有用户首次运行 `init` 时，程序从 `crypto-perp/` 和 `stock-perp/` 按顺序合并去重，保留旧目录。合并后的配置关闭下单，杠杆和各项上限取较小值，最低现金预留比例取较大值。只有原白名单都为 `[]` 时才继续跟随全部自选，否则使用原有效白名单的并集。再次运行 `init` 不会覆盖已有文件。

相同的模拟账户只保留一份，资金不会翻倍。若仅一份账户改过，沿用该账户。若两份都改过且内容不同，程序会停止导入，请核对后写入统一的 `.friestrader/linear/paper_account.json` 再运行 `init`。旧研究记录和回测留在原目录。旧 CSV 可导入 `linear` 回测，同一代码的不同旧产品类别不能拼接。旧市场名不再作为命令行参数接受，定时任务也需改用 `--market linear`，只保留一项永续任务。

| 文件 | 用途 |
| --- | --- |
| `risk_rules.json` | `universe.symbols` 是研究、模拟和默认回测列表。`execution.leverage` 只控制模拟。保留 `mode=dry_run`、`category=linear` 和 `market=linear` |
| `paper_account.json` | 手动维护的模拟快照。初始钱包 1,000 USDT，`cash_usdt` 含已占用保证金。持仓以交易对为键，每项填写 `side`（long 或 short）、`quantity`、`average_cost` 和 `entry_date`（YYYY-MM-DD） |
| `auto.json` | 独立的网络、提交开关、交易白名单、限额与杠杆。`"symbols": []` 跟随本市场全部自选。非空数组只允许列出的自选标的 |
| `auto-demo.json`、`auto-mainnet.json` | 启用后生成的策略账本，绑定环境、市场、密钥指纹、初始分配额及杠杆，不要改写、互换或删除 |

**空数组会让后来新增的自选也进入自动交易白名单。** 配置为 `"symbols": []` 时，加密货币、美股和商品自选都会纳入。改为 `"symbols": ["ETHUSDT", "XAUUSDT"]` 可限定为这两个标的。列表仅从同目录的 `risk_rules.json` 读取，缺少字段、`null`、空字符串和空自选均会报错。要停用提交，请设置 `"enabled": false`。运行中的 `--daily` 或 `--continuous` 任务检测到配置变化后会停止，核对后重新启动。

可选的 A、B 两阶段需按 [README](README.md) 安装并登录 Codex，运行会消耗模型用量。

```powershell
python friestrader.py a --market linear
python friestrader.py b --market linear
```

A 用公开日线生成方向，Codex 补充消息与风险点评，结果保存在该市场的 `pending_proposals.jsonl` 和 `history/`。B 要求当天同市场、同标的的 A 记录，复核方向、价格和纸面持仓，生成 `trade_log.jsonl` 和 `trade_log_recent.md`。只有程序计算的信号和数量进入预览。模型文本、A/B 文件和模拟账户均不参与自动下单。

## 4. 自动交易的决策规则

- 使用已收盘 UTC 日线。5 日均价和最新收盘价都高于 20 日均价才做多，都低于才做空，否则保持空仓。已有仓位遇到方向变化、标记价逆向达到默认 7%，或查询到的强平价距离标记价不足 10%，触发只减仓检查。存在退出信号时，本轮不新开、不反手。
- 每仓目标初始保证金为策略权益乘以 [MARGIN_FRACTION](scripts/perp_strategy.py)（当前 5%），还受单仓上限、最多同时持仓数、预留现金、日亏损和周亏损限制。亏损计算包含确认的成交损益、手续费及已同步的资金费。提交前复核交易所单向仓位、实际杠杆、挂单和全仓可用保证金。每笔新仓额外预留名义金额的 0.2%。
- 新开仓要求资金费率绝对值不超过 0.3%，标记价与限价各自偏离指数价不超过 2%。按买一卖一生成[限价 IOC 订单](https://bybit-exchange.github.io/docs/v5/order/create-order)，数量按步长向下取整。订单会立即成交可成交部分并取消剩余部分。程序不会为满足最小订单额放大仓位。
- 单次提交和 `--daily` 在同一市场、同一网络每个 UTC 日最多执行一轮，每个合约最多尝试一单。Demo 持续运行的例外见下文。初始 `allocation_usdt=1000`，`max_order_usdt=100`，`max_daily_usdt=200`，`max_orders_per_day=4`，`max_spread_bps=25`。限额按**名义金额**统计，减仓同样受限。尝试过的拒单、撤单也占用当日额度。
- **本程序没有盘中保护单。** 日线检查只在命令运行时发生。价差、限额、空盘口、网络故障或部分成交均可能留下仓位。出现 `警告` 或未确认回执时，请及时核对 Bybit 上的实际持仓与挂单。

## 5. Demo 模拟盘和主网实盘

先只运行公开预览。它读取对应网络的账本及公开行情，不验证账户权限、杠杆或实际可用余额。

```powershell
python friestrader.py auto --market linear
```

只有要提交订单时才执行以下配置。签名接口使用 Node.js 20.6+，直接连接 Bybit V5，不经过模型或研究 MCP。

1. 在 Bybit 主站切换到[模拟交易](https://bybit-exchange.github.io/docs/v5/demo)，使用独立的模拟账户。开仓需普通全仓 `REGULAR_MARGIN`、单向持仓 `positionIdx=0`，合约杠杆须与 `auto.json` 相同，默认 1 倍。程序不会修改账户模式或转入资金。已有手工持仓、其他机器人或未完成的订单可能使提交被拒绝。
2. 在模拟交易账户内创建专用交易密钥，填写根目录的 `.env.trading.demo`，保留 `BYBIT_NETWORK=demo`。填写 `BYBIT_API_KEY`，再填 HMAC 的 `BYBIT_API_SECRET` 或 RSA 的 `BYBIT_API_PRIVATE_KEY_PATH`。只开放必要的合约交易及账户、持仓、订单、交易日志读取权限。可另配 `.env.demo` 只读密钥，用 `python friestrader.py balance` 查询模拟余额。
3. 核对 `.friestrader/linear/auto.json` 中的白名单、名义金额上限和杠杆，保持 `network` 为 `demo`。确认后才将 `enabled` 改为 `true`。现货和永续的开关独立，两者在同一环境共用交易凭据和账户资金，额度分别计算。

### 检查仓位与同步 Demo 杠杆

先用交易凭据只读核对整个白名单。命令读取[仓位](https://bybit-exchange.github.io/docs/v5/position)及挂单，显示账户杠杆和策略目标。指定的环境须与 `auto.json` 一致。主网可使用 `--check-positions mainnet`。

```powershell
python friestrader.py auto --market linear --check-positions demo
```

Demo 可能对尚未使用的合约返回空的 `positionStatus`。只有确认单向空仓、方向与价格为空、`isReduceOnly=false` 时才接受该特殊返回。主网、有仓位或风险状态不允许使用这一例外。

确认要修改模拟账户后，单独执行以下命令。它要求 `network=demo`、`enabled=true`，使用 `auto.json` 的 `leverage` 为目标，按白名单批量[设置杠杆](https://bybit-exchange.github.io/docs/v5/position/leverage)。每次写入前重新核对空仓、无挂单和本地授权，写入后回读。已匹配的合约保持原样。

```powershell
python friestrader.py auto --market linear --sync-leverage demo
```

同步只支持 Demo，不下单，不占用每日交易轮次。已完成的设置不会自动回滚。若中途失败，先运行只读检查，核对已经生效的标的。预览、对账和下单均不会自动改杠杆。主网杠杆不符时请在交易所核对。

### 提交订单

以下命令在有信号且通过检查时会提交 **Demo 模拟订单**。模拟成交结果可能与实盘不同。

```powershell
python friestrader.py auto --market linear --submit demo
```

**主网会动用真实资金。** 主网只读余额用 `python friestrader.py balance --network mainnet`。实盘下单须单独创建 `.env.trading`，使用主网交易凭据和 `BYBIT_NETWORK=mainnet`，将永续配置设为 `network=mainnet`、`enabled=true`，再显式执行 `python friestrader.py auto --market linear --submit mainnet`。默认未启用。

加 `--daily` 会立即运行一次，随后按 UTC 日重复。北京时间每天 08:01 检查现货、08:03 检查全部永续。每个命令只运行指定市场。现货和永续共用运行锁，请错开启动时间。

### Demo 永续持续运行

```powershell
python friestrader.py auto --market linear --submit demo --continuous
```

仅限 `--submit demo`，不能与 `--daily` 同用。启动后立即检查，随后每 5 分钟用已收盘日线和最新标记价复查，不切换到分钟线。

程序在前台运行，请保持终端打开、电脑唤醒。运行满 24 小时后仍会继续检查。按 Ctrl+C 停止，停止时不自动平仓。检测到 `AUTO_STOP`、配置变化、仓位与账本不符或订单结果无法确认时，程序也会停止。

行情或账户查询遇到可识别的临时网络故障时，程序会在下轮重新检查，不补跑错过的轮次。提交结果未知时请先对账，程序不会重发订单。

**每个 UTC 日，同一合约通常最多尝试一单。** 只有 Demo 永续持续运行时，当天开仓成交后，若触发止损、趋势退出或强平缓冲规则，可再尝试一次反向只减仓单（`reduceOnly`），数量不超过开仓实际成交量。即使减仓被拒绝或只成交一部分，当天也不会再尝试该合约。

开仓和减仓共用当日笔数与金额额度，按 UTC 零点（北京时间 08:00）重置。例如，若 `max_orders_per_day` 为 4，已尝试 4 笔开仓后，当天就没有剩余笔数用于减仓。程序不预留平仓额度，轮询不能保证止损成交。

## 6. 暂停和对账

在项目根目录执行以下命令可阻止现货和永续继续提交。停止不会撤销已经发出的请求，也不会平掉已有仓位。检查账户后再手动移除停止文件。

```powershell
New-Item -ItemType File -Path .friestrader/AUTO_STOP
```

超时或回执不确定时，程序保留 `Pending`，禁止自动重发。Demo 订单记录仅保留 7 天，请尽快用原交易密钥和原环境执行以下对账命令。主网请把末尾参数改为 `mainnet`。

```powershell
python friestrader.py auto --market linear --sync demo
```

`--sync` 仅核实未决订单和已结算[资金费流水](https://bybit-exchange.github.io/docs/v5/account/transaction-log)，不创建新订单。按订单更新时间近似成交时刻，只计入策略持仓时段内的收支，重查最近 48 小时并按交易 ID 去重。交易所流水可能延迟。资金费同步失败时暂停开仓，仍可尝试符合规则的只减仓订单。若手工干预、拆股、强平或账户状态变化导致账本与实际持仓不一致，先停机并核实差异，不要删除账本后重试。

**旧交易账本不自动合并。** 同一网络存在旧永续账本时，`--sync` 按原订单标识分别对账，统一的 `--submit` 会被阻止，避免重复下单。对账本身不会把旧持仓转入新账本，也不会解除这一限制。公开预览只使用 `linear/` 下的账本。
