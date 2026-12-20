# Bybit 永续合约使用指南

在项目根目录用 PowerShell 运行。行情和回测需要 Python 3.10+。模拟或正式交易前会生成或复用[美股收盘日报](../README.md#美股收盘日报)，生成时需登录 Codex CLI。**加密货币、美股和商品永续统一使用 `--market linear`**，共用一份自选、模拟账户和交易限额。现货使用 `--market spot`，配置独立。

**永续合约是衍生品，开多不代表持有股票或实物商品。** 程序通过 Bybit V5 的 `category=linear` 查询[产品规格](https://bybit-exchange.github.io/docs/v5/market/instrument)，逐个核对交易状态、结算币、合约类型和分类。接受 `symbolType=stock` 且 `marketRegion=US` 的美股合约，以及 `symbolType=commodity` 的商品合约。加密永续要求空的 `symbolType` 且无地区或传统金融标记。填写交易所的完整代码，例如 AMD 对应 `AMDSTOCKUSDT`。不接受 ETF、反向或交割合约。

## 1. 先看行情和模拟订单

```powershell
python friestrader.py init
python friestrader.py config
python friestrader.py quote --market spot --symbols BTCUSDT
python friestrader.py quote --market linear --symbols ETHUSDT BTCUSDT ANTUSDT CLUSDT XAGUSDT XAUUSDT
python friestrader.py paper --market linear
```

- `init` 在根目录创建或导入[本地配置](../README.md#本地配置) `config.json`。`config` 在本机校验并显示脱敏摘要。
- `quote` 默认查询 Demo，添加 `--network mainnet` 查询主网。永续行情包括买一、卖一、最新价、标记价、指数价、资金费率、数量步长和最低名义金额。资金费率 0.0001 表示本期 0.01%。
- `paper` 默认使用 `linear`。它并发读取自选和模拟持仓的主网公开行情，按模拟账户计算开平仓数量，不连接私人账户、不写入成交。增强模式读取 `linear.auto` 的单笔、单日、笔数和价差限制，但仍按模拟账户及研究自选预览。要按实际自动交易白名单检查，使用 `python friestrader.py auto --market linear`。
- `看多`、`看空`、`观望` 表示日线信号。通过风控后，程序另列 `开多`、`开空`、`平多` 或 `平空`，后面依次显示数量、限价和名义金额。平仓方向的订单只减仓，可能仅平掉部分仓位。
- `quote` 用 `—` 表示缺失报价。`买卖盘不全，跳过` 表示买一或卖一为空，程序不会跨环境补价。

## 2. 回测

```powershell
python friestrader.py backtest --market linear --demo
python friestrader.py backtest --market linear --symbols ETHUSDT ANTUSDT XAUUSDT --start 2026-12-01 --end 2026-12-18 --cash 10000 --leverage 2
```

日期取 UTC，含起止日，最晚到昨天。原策略预热 20 根日线，增强版最多预热 60 根，至少需要 28 根日线才能计算 ADX。回测区间本身必须有连续行情。报告写入 `.test/backtests/linear/<时间>/report.html`，同目录包含日线、权益、成交、资金费及参数快照。

`config.json` 的 `backtest` 提供初始资金 `cash`、手续费 `fee_bps`、滑点 `slippage_bps` 和永续杠杆 `leverage`。单次回测可用 `--cash`、`--fee-bps`、`--slippage-bps`、`--leverage` 覆盖对应默认值。回测杠杆与 `paper` 的模拟杠杆、自动下单杠杆分别设置。

### 对照回测

```powershell
python friestrader.py backtest --market linear --demo --strategy legacy --symbols BTCUSDT ETHUSDT
python friestrader.py backtest --market linear --demo --strategy enhanced --symbols BTCUSDT ETHUSDT
python friestrader.py compare <原版报告目录> <增强版报告目录>
```

将最后一条命令的两个参数替换为前两次输出的目录。两组应使用相同数据、杠杆、初始资金、成本和共同风控。对照包括手续费后净收益、回撤、换手、多空平仓表现和分季度结果。增强版还模拟交易限额，注意对照持仓总额占权益比例。不要把仓位缩小导致的回撤差异归因于选股。

- 回测只在每日 UTC 零点计算入场。增强版读取此前已收盘的小时线，另存 `hourly.csv` 与 `signals.csv`。导入增强历史数据时同时传 `--csv 日线文件 --hourly-csv 小时文件`。小时文件表头为 `symbol,time_ms,open,high,low,close,volume,turnover`，时间为 UTC 整点起始毫秒，覆盖开始日前 10 天至结束日。虚构小时线只用于验证流程。
- 默认按每日开盘检查止损、以日开盘估算资金费。增强版可另加 `--intraday-stops`，按小时开盘价检查止损和估算资金费。该模式与原版结算口径不同，不能用于 `compare`。历史回测不读取今天的 AI 日报，无法评估新闻过滤的贡献。
- 用 `--min-adx`、`--min-volume-ratio` 和 `--max-atr-pct` 可以仅覆盖本次增强回测的阈值。选择参数后，请在未参与选择的后续区间再验证。回测不会回写自动交易参数。

永续杠杆仅接受整数 1 至 3，默认为 1。在线回测使用主网[历史资金费率](https://bybit-exchange.github.io/docs/v5/market/history-fund-rate)，用当日开盘价估算金额。UTC 零点先结算旧仓，再进行开盘交易。离线 `--demo` 使用虚构数据。`--csv 文件路径` 接受 UTF-8 表头 `market,symbol,date,open,high,low,close,volume,turnover`，市场名必须匹配。两种离线方式均按零资金费处理，即使导入先前在线回测导出的日线，结果也可能不同。

**回测按逐仓估算风险，自动开仓仅支持统一账户的普通全仓模式。** 回测以名义金额的 0.5% 估算维持保证金，用区间内最不利价格估算强平，无法还原真实标记价、风险档位、盘口或撮合情况。增强版采用本地单笔、单日和笔数上限，模拟额度不足带来的部分减仓或退出失败，原版不模拟这些限额。全仓模式下，账户内的其他抵押品和持仓也会影响可用保证金与强平风险。策略分配金额不能隔离真实账户损失。

## 3. 配置自选列表并运行 Codex 研究

通过以下命令离线核对合并后的自选和自动交易白名单，无需访问账户。

```powershell
python friestrader.py watchlist --market linear
```

**在根目录 `config.json` 的 `linear` 下编辑永续配置。** 全新安装的示例自选为 ETHUSDT 和 ANTUSDT。首次导入时沿用已有的统一永续设置。若只有旧版 `crypto-perp/` 和 `stock-perp/`，程序按顺序合并去重，保留旧目录。合并后的配置关闭下单，杠杆和各项上限取较小值，最低现金预留比例取较大值。只有原白名单都为 `[]` 时才继续跟随全部自选，否则使用原有效白名单的并集。再次运行 `init` 不会覆盖已有的 `config.json`。

相同的模拟账户只保留一份，资金不会翻倍。若仅一份账户改过，沿用该账户。若两份都改过且内容不同，程序会停止导入，请核对后写入统一的 `.friestrader/linear/paper_account.json` 再运行 `init`。旧研究记录和回测留在原目录。旧 CSV 可导入 `linear` 回测，同一代码的不同旧产品类别不能拼接。旧市场名不再作为命令行参数接受，定时任务也需改用 `--market linear`，只保留一项永续任务。

| 配置项 | 用途 |
| --- | --- |
| `linear.risk_rules` | `universe.symbols` 是研究、模拟和默认回测列表。`execution.leverage` 只控制模拟。保留 `mode=dry_run`、`category=linear` 和 `market=linear` |
| `linear.paper_account` | 手动维护的模拟快照。初始钱包 1,000 USDT，`cash_usdt` 含已占用保证金。持仓以交易对为键，每项填写 `side`（long 或 short）、`quantity`、`average_cost` 和 `entry_date`（YYYY-MM-DD） |
| `linear.auto` | 独立的网络、提交开关、交易白名单、限额与杠杆。`"symbols": []` 跟随本市场全部自选。非空数组只允许列出的自选标的 |

**空数组会让后来新增的自选也进入自动交易白名单。** `linear.auto.symbols` 为 `[]` 时，加密货币、美股和商品自选都会纳入。改为 `["ETHUSDT", "XAUUSDT"]` 可限定为这两个标的。自选只取自 `linear.risk_rules.universe.symbols`，缺少字段、`null`、空字符串和空自选均会报错。要停用提交，请将 `linear.auto.enabled` 设为 `false`。运行中的 `--daily` 或 `--continuous` 任务检测到配置变化后会停止，核对后重新启动。

策略账本仍保存在 `.friestrader/linear/` 下。`auto-demo.json`、`auto-mainnet.json` 分别绑定环境、市场、密钥指纹、初始分配额及杠杆，不要改写、互换或删除。

可选的 A、B 两阶段需按 [README](../README.md) 安装并登录 Codex，运行会消耗模型用量。

```powershell
python friestrader.py a --market linear
python friestrader.py b --market linear
```

A 用公开日线生成方向，Codex 补充消息与风险点评，结果保存在该市场的 `pending_proposals.jsonl` 和 `history/`。B 要求当天同市场、同标的的 A 记录，复核方向、价格和纸面持仓，生成 `trade_log.jsonl` 和 `trade_log_recent.md`。A/B 的点评和模拟账户不参与自动下单。独立的每日美股筛选结果供各入口复用。

## 4. 自动交易的决策规则

全新安装默认使用增强策略。旧配置若缺少 `strategy`，保留原技术策略。下例是 `config.json` 中 `linear.risk_rules.strategy` 的完整取值。切换 `mode` 为 `legacy` 可恢复原技术规则。两种模式均使用美股日报筛选。修改后运行 `python friestrader.py config` 核对并重新启动任务。

```json
{
  "mode": "enhanced",
  "risk_fraction": 0.003,
  "filters": { "min_adx": 20, "min_volume_ratio": 0.8, "max_atr_pct": 0.08 },
  "factors": {
    "weights": {
      "daily": 25, "trend_4h": 20, "momentum_1h": 10,
      "adx": 15, "volume": 10, "separation": 10
    },
    "adx_full_score": 40,
    "volume_ratio_full_score": 1.5,
    "separation_atr_full_score": 2,
    "atr_stop_multiplier": 2,
    "min_stop_pct": 0.01,
    "report_weight_pct": 30
  }
}
```

| 参数 | 调整作用 |
| --- | --- |
| `filters` | `min_adx`、`min_volume_ratio`、`max_atr_pct` 分别设置 ADX 下限、量比下限和 ATR 占收盘价的比例上限 |
| `factors.weights` | 六项技术因子的相对权重。每项可取 0 至 100，不能全部为 0，合计无需等于 100 |
| `factors` 中的 `adx_full_score`、`volume_ratio_full_score`、`separation_atr_full_score` | 分别指定 ADX、量比、均线间距（以 ATR 为单位）达到满分的水平 |
| `factors.atr_stop_multiplier`、`factors.min_stop_pct` | 止损距离的 ATR 倍数和最低比例。`0.01` 代表 1% |
| `factors.report_weight_pct` | 日报权重，大于等于 0 且小于 100。`30` 代表 30%，设为 0 时美股仍须通过日报风险筛选 |
| `risk_fraction` | 单笔价格风险预算占权益的比例。`0.003` 代表 0.3% |

**增强模式**按以下默认参数处理。

1. 日线 MA5 与最近收盘价须同时位于 MA20 同一侧。ADX14 至少 20、日成交量至少为此前 20 日均量的 0.8 倍，ATR14 占收盘价低于 8%。横盘、分歧和极端波动时暂停新仓。
2. 最新已收盘 4 小时 K 线沿用相同的 5/20 趋势规则，最近 3 个完整小时的涨跌方向也须一致。只要缺少确认就不开仓。小时行情异常时仍保留日线退出及已有仓位风险检查。
3. 日线方向、4 小时趋势、小时动量、ADX、量比、均线间距的相对权重依次为 25、20、10、15、10、10。程序按总权重归一化，得到带日线方向符号的百分制技术分。RSI14、MACD、布林带用于复盘。增强模式按**技术 70%、日报倾向 30%**计算综合分，候选按取整前的综合分绝对值降序处理，同分时按合约代码排序。
4. 只有 Bybit 确认为美国股票的合约才使用日报，优先按 `underlyingTicker` 匹配，缺失时从代码移除 USDT 和 STOCK 后缀。日报无法使用、未覆盖该股或风险为高时暂停相应美股新仓。日报不会创建标的、改变方向或拦截平仓。持仓出现退出条件时无需等待模型。
5. 每日以两倍 ATR 除以收盘价计算止损距离，最低 1%，硬止损上限优先。目标名义金额不超过权益乘以 `risk_fraction` 再除以止损距离，也受原保证金及订单上限约束。默认 0.3% 为单笔价格风险预算，不能保证亏损上限。价格跳空、费用、额度和成交情况均会影响结果。

**综合分计算**

技术分、倾向分和综合分均为 −100 至 +100。Codex 在生成日报时根据可核实的证据直接给出整数倾向分，正分偏多，负分偏空，0 为中性。旧版十分制缓存需要重新评估，程序不会按比例换算旧分。

日报权重为 `report_weight_pct / 100`，其余权重分配给技术分。默认按 `技术分 × 0.7 + 倾向分 × 0.3` 计算，按取整前的分数排序，终端显示时四舍五入到整数。例如技术 +73、倾向 +23，综合分为 +58。看空时负倾向会增强空头信号的排序优势。技术分为 0 或反向倾向完全抵消了技术分时，综合分为 0，日报不能改变方向。分值不代表概率。

加密货币、商品以及没有可用个股倾向的合约，日报项均按 0 计算，默认权重下技术项最高 70 分。美股开仓仍须通过日报筛选。历史回测没有当时的日报，只按原始技术分排序。

终端依据交易所产品类型分组显示信号，先列加密永续，再列美股及商品永续（包括黄金）。组内按取整前的综合分绝对值从高到低排列，同分或没有综合分时按合约代码排列。分组仅用于查看，订单仍按原策略跨组处理，共用资金和限额。

增强模式下，每份合约的第一行显示信号、标记价和操作，仅在继续持仓或顺势开仓时于行末显示止损比例。第二行显示行情状态、技术条件说明和其他拦截原因。第三行依次显示综合分、技术分、日报倾向、事件风险和 ADX。加密货币和商品省略两个日报字段。终端较窄时，内容在字段之间换行。

量比用最新已收盘日线的成交量除以前 20 日平均成交量。前 20 日的零值也计入平均，只要其中一天有成交量，就可正常计算。最新日成交量为 0 时，量比为 0。前 20 日记录全为 0 时，程序提示核查数据并暂停开仓。数据缺失和数值无效会单独说明，不会按零值计算。

个股事件风险用绿色表示低、黄色表示中、橙色表示中高、红色表示高。日报拦截开仓时，倾向显示为 `—`。个股高风险只显示红色的「高」，没有个股评级时事件风险显示为 `—`。

**共同限制**

- 日线退出方向使用已收盘 UTC 日线。已有仓位遇到日线转为观望或反向、标记价逆向达到止损距离，或查询到的强平价距离标记价达 10% 以内，触发只减仓检查。原策略使用固定硬止损，默认 7%。存在退出信号时，本轮不新开、不反手。
- 每仓目标初始保证金为策略权益乘以 [MARGIN_FRACTION](../scripts/perp_strategy.py)（当前 5%），还受单仓上限、最多同时持仓数、预留现金、日亏损和周亏损限制。亏损计算包含确认的成交损益、手续费及已同步的资金费。提交前复核交易所单向仓位、实际杠杆、挂单和全仓可用保证金。每笔新仓额外预留名义金额的 0.2%。
- 新开仓要求资金费率绝对值不超过 0.3%，标记价与限价各自偏离指数价不超过 2%。按买一卖一生成[限价 IOC 订单](https://bybit-exchange.github.io/docs/v5/order/create-order)，数量按步长向下取整。订单会立即成交可成交部分并取消剩余部分。程序不会为满足最小订单额放大仓位。
- 单次提交和 `--daily` 在同一市场、同一网络每个 UTC 日最多执行一轮，每个合约最多尝试一单。Demo 持续运行的例外见下文。初始 `allocation_usdt=1000`，`max_order_usdt=100`，`max_daily_usdt=200`，`max_orders_per_day=4`，`max_spread_bps=25`。限额按**名义金额**统计，减仓同样受限。尝试过的拒单、撤单也占用当日额度。
- **本程序没有盘中保护单。** 日线检查只在命令运行时发生。价差、限额、空盘口、网络故障或部分成交均可能留下仓位。出现 `警告` 或未确认回执时，请及时核对 Bybit 上的实际持仓与挂单。

## 5. Demo 模拟盘和主网实盘

先只运行公开预览。它读取对应网络的账本及公开行情，不验证账户权限、杠杆或实际可用余额。

```powershell
python friestrader.py auto --market linear
```

只有要提交订单时才执行以下配置。签名接口使用 Node.js 20.6+，直接连接 Bybit V5，不经过模型或研究 MCP。

1. 在 Bybit 主站切换到[模拟交易](https://bybit-exchange.github.io/docs/v5/demo)，使用独立的模拟账户。开仓需普通全仓 `REGULAR_MARGIN`、单向持仓 `positionIdx=0`，合约杠杆须与 `linear.auto.leverage` 相同，默认 1 倍。程序不会修改账户模式或转入资金。已有手工持仓、其他机器人或未完成的订单可能使提交被拒绝。
2. 在模拟交易账户内创建专用交易密钥，填入 `config.json` 的 `credentials.demo.trading`，保留 `"BYBIT_NETWORK": "demo"`。填写 `BYBIT_API_KEY`，再填 HMAC 的 `BYBIT_API_SECRET` 或 RSA 的 `BYBIT_API_PRIVATE_KEY_PATH`。只开放必要的合约交易及账户、持仓、订单、交易日志读取权限。可另在 `credentials.demo.readonly` 填入只读密钥，用 `python friestrader.py balance` 查询模拟余额。
3. 核对 `linear.auto` 中的白名单、名义金额上限和杠杆，保持 `network` 为 `demo`。确认后才将 `enabled` 改为 `true`。现货和永续的开关独立，两者在同一环境共用交易凭据和账户资金，额度分别计算。

### 检查仓位与同步 Demo 杠杆

先用交易凭据只读核对整个白名单。命令读取[仓位](https://bybit-exchange.github.io/docs/v5/position)及挂单，显示账户杠杆和策略目标。指定的环境须与 `linear.auto.network` 一致。主网可使用 `--check-positions mainnet`。

```powershell
python friestrader.py auto --market linear --check-positions demo
```

Demo 可能对尚未使用的合约返回空的 `positionStatus`。只有确认单向空仓、方向与价格为空、`isReduceOnly=false` 时才接受该特殊返回。主网、有仓位或风险状态不允许使用这一例外。

确认要修改模拟账户后，单独执行以下命令。它要求 `linear.auto` 中的 `network` 为 `"demo"`、`enabled` 为 `true`，使用 `linear.auto.leverage` 为目标，按白名单批量[设置杠杆](https://bybit-exchange.github.io/docs/v5/position/leverage)。每次写入前重新核对空仓、无挂单和本地授权，写入后回读。已匹配的合约保持原样。

```powershell
python friestrader.py auto --market linear --sync-leverage demo
```

同步只支持 Demo，不下单，不占用每日交易轮次。已完成的设置不会自动回滚。若中途失败，先运行只读检查，核对已经生效的标的。预览、对账和下单均不会自动改杠杆。主网杠杆不符时请在交易所核对。

### 提交订单

以下命令在有信号且通过检查时会提交 **Demo 模拟订单**。模拟成交结果可能与实盘不同。

```powershell
python friestrader.py auto --market linear --submit demo
```

**主网会动用真实资金。** 主网只读余额用 `python friestrader.py balance --network mainnet`。实盘下单须在 `credentials.mainnet.trading` 填写主网交易凭据，保留 `"BYBIT_NETWORK": "mainnet"`，将 `linear.auto` 设为 `"network": "mainnet"`、`"enabled": true`，再显式执行 `python friestrader.py auto --market linear --submit mainnet`。默认未启用。

加 `--daily` 会立即运行一次，随后按 UTC 日重复。北京时间每天 08:01 检查现货、08:03 检查全部永续。每个命令只运行指定市场。现货和永续共用运行锁，请错开启动时间。

### Demo 永续持续运行

```powershell
python friestrader.py auto --market linear --submit demo --continuous
```

仅限 `--submit demo`，不能与 `--daily` 同用。启动后立即检查，随后每 5 分钟用已收盘日线和最新标记价复查，不切换到分钟线。

Demo 永续每轮先同步账本，依次核实未决订单、账本持仓、手动全平和资金费，再读取日报、计算信号。交易前仍会检查实际仓位、挂单和杠杆。每轮不必另外执行 `--sync demo`。

程序在前台运行，请保持终端打开、电脑唤醒。运行满 24 小时后仍会继续检查。按 Ctrl+C 停止，停止时不自动平仓。检测到 `AUTO_STOP`、配置变化、无法核实的仓位差异或订单结果无法确认时，程序也会停止。

行情或账户查询遇到可识别的临时网络故障时，程序会在下轮重新检查，不补跑错过的轮次。提交结果未知时请先对账，程序不会重发订单。

**每个 UTC 日，同一合约通常最多尝试一单。** 只有 Demo 永续持续运行时，当天开仓成交后，若触发止损、趋势退出或强平缓冲规则，可再尝试一次反向只减仓单（`reduceOnly`），数量不超过开仓实际成交量。即使减仓被拒绝或只成交一部分，当天也不会再尝试该合约。

开仓和减仓共用当日笔数与金额额度，按 UTC 零点（北京时间 08:00）重置。增强模式每笔新仓预留一笔同名义金额的减仓额度。每日上限 4 笔且没有其他订单时，最多先开 2 笔。原策略不预留。预留额度不改变同一合约的重复下单限制，不能保证止损成交或完全平仓。

## 6. 暂停和对账

在项目根目录执行以下命令可阻止现货和永续继续提交。停止不会撤销已经发出的请求，也不会平掉已有仓位。检查账户后再手动移除停止文件。

```powershell
New-Item -ItemType File -Path .friestrader/AUTO_STOP
```

超时或回执不确定时，程序保留 `Pending`，禁止自动重发。Demo 订单记录仅保留 7 天，请尽快用原交易密钥和原环境执行以下对账命令。主网请把末尾参数改为 `mainnet`。

```powershell
python friestrader.py auto --market linear --sync demo
```

`--sync` 只读取交易所并更新本地账本，不创建新订单。它会核实未决订单和已结算[资金费流水](https://bybit-exchange.github.io/docs/v5/account/transaction-log)。自动订单按更新时间近似成交时刻，只计入策略持仓时段内的收支，重查最近 48 小时并按交易 ID 去重。交易所流水可能延迟。常规资金费同步失败时暂停开仓，仍可尝试符合规则的只减仓订单。

**Demo 永续手动全平**适用于每轮自动同步和单独执行 `--sync demo`。当本地仍有仓位且交易所已空仓、无挂单时，程序读取该合约的 [Bybit 成交记录](https://bybit-exchange.github.io/docs/v5/order/execution)，核对最近 7 天内的原始开仓和一笔对应的网页全平订单。同一平仓单可在同一 UTC 日分多次成交。全部匹配后，程序将原账本备份到 `.friestrader/linear/backups/`，在 `manual_closes` 中单独记录成交。原自动订单和下单次数不变，已实现盈亏计入平仓金额及手续费，资金费计算到最后一笔平仓成交之前。该合约在平仓当天不再自动开仓，下一个 UTC 日（北京时间 08:00）恢复正常筛选。

手动部分减仓、反向开仓、强平、挂单或缺少完整成交凭据时，程序停止并保留原有记录。主网及旧账本不自动导入手工成交。请核实差异，不要删除账本后重试。

**旧交易账本不自动合并。** 同一网络存在旧永续账本时，`--sync` 按原订单标识分别对账，统一的 `--submit` 会被阻止，避免重复下单。对账本身不会把旧持仓转入新账本，也不会解除这一限制。公开预览只使用 `linear/` 下的账本。
