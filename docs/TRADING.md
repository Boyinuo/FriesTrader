# 日线策略 · 历史回测与 Bybit 现货自动下单

本页介绍默认的 `spot` 市场。加密货币、美股与商品永续统一使用 `--market linear`，共用一份永续风控、启用开关和订单账本。现货设置与永续设置相互独立。详见[永续合约使用指南](PERPETUALS.md)。

在项目根目录用 PowerShell 执行。回测只需 Python 3.10+。现货研究、预览和自动交易会触发共享的[美股收盘日报](../README.md#美股收盘日报)，生成日报需要登录 Codex CLI。美股筛选不改变现货订单。签名请求另需 Node.js 20.6+。运行一次 `python friestrader.py init` 创建或导入[本地配置](../README.md#本地配置)。现货参数在根目录 `config.json` 的 `spot` 中。

**只有显式提交命令会下单。** `auto` 默认仅访问公开行情。`auto --submit demo` 使用虚拟资金，`auto --submit mainnet` 会动用真实资金。`demo` 子命令用于离线示例。请保持 `spot.risk_rules.execution.mode` 为 `dry_run`。

## 历史回测

离线演示使用一年的虚构数据。第二条命令会下载 [Bybit 公开日线](https://bybit-exchange.github.io/docs/v5/market/kline)，无需交易凭据。

```powershell
python friestrader.py backtest --demo
python friestrader.py backtest --start 2025-01-01 --end 2025-12-31 --symbols BTCUSDT ETHUSDT --cash 10000 --fee-bps 10 --slippage-bps 5
```

- 日期含首尾，使用 UTC，只能到昨天。`config.json` 的 `backtest` 中，`cash` 默认 10,000 USDT，单边手续费 `fee_bps` 默认 10 个基点（0.10%），单边不利滑点 `slippage_bps` 默认 5 个基点（0.05%）。显式命令行参数只覆盖本次回测。
- 未传 `--symbols` 时使用 `spot.risk_rules.universe.symbols` 的自选列表。未初始化时使用[默认风控模板](../templates/risk_rules.json)。回测始终使用主网公开数据、本地 CSV 或指定的虚构数据。
- 结果保存在每次独立的 `.test/backtests/spot/<UTC 时间>/`。在浏览器打开 `report.html` 查看中文指标、资金和回撤曲线、触发原因及成交明细。原始输入见 `candles.csv`，按日权益见 `equity.csv`，模拟成交见 `trades.csv`，指标、参数和规则快照见 `summary.json`。

要复现刚才的结果，可以用相同规则、交易对、日期和交易成本，重新读取输出的日线。

```powershell
$report = Get-ChildItem .test/backtests/spot -Directory | Sort-Object Name -Descending | Select-Object -First 1
python friestrader.py backtest --csv "$($report.FullName)/candles.csv" --start 2025-01-01 --end 2025-12-31 --symbols BTCUSDT ETHUSDT --cash 10000 --fee-bps 10 --slippage-bps 5
```

自行准备的 CSV 使用 UTF-8，列为 `symbol,date,open,high,low,close,volume,turnover`。每行代表某个交易对的一个 UTC 自然日，成交量以基础币计，成交额以 USDT 计。每个交易对需包含回测区间和此前至少 364 天的完整日线。若均线或波动率窗口更长，须覆盖最长窗口。重复、缺日或不合法的 OHLC 会导致回测停止。

### 结果如何解读

策略每天只使用过去已收盘的日线和当日开盘价。买入预算含手续费，成交价按滑点向不利方向调整。每日收盘估值，期末不强平。基准在首日等额买入全部选定币种，计入相同的买入成本。最大回撤按每日收盘权益相对历史高点计算，夏普比率按 365 天、零无风险利率折算。胜率和平均盈亏比按卖出笔数统计，分档止盈逐笔计数。

回测假设可以按给定滑点成交，未模拟盘口深度、交易所最小金额、精度、未成交、部分成交、实盘单笔和单日上限。实盘使用运行时的买一或卖一报价。两者的结果可能不同。日线回测无法还原盘中止损或 AI 当时对新闻的判断，历史表现也不能保证未来收益。

## 共用的日线规则

[策略实现](../scripts/strategy.py) 从 `spot.risk_rules` 读取参数，不使用 AI 研究报告、手工模拟账户或交易预览。默认执行以下规则。

1. 未持有的币种要求前一日成交额至少 100 万 USDT、收盘不低于 200 日均线、60 日动量为正。在此基础上，60 日涨幅达到 10%、前日成交量达到再前 30 日均量的 2 倍、收盘距 52 周高点不超过 3%，满足一项即可。
2. 开仓价格高于前收 3% 以上或高于 20 日均价 10% 以上时跳过。按 60 日动量从高到低排序。`spot.risk_rules.position_sizing.technical_position_pct` 指定目标仓位占权益的比例，默认 `0.06`（6%）。实际仓位取该比例与单币上限的较小值，保留现金缓冲并限制持仓数。不加仓。
3. 已持有币种先检查动态止损，再检查前收跌破趋势均线，最后按盈利档位依次计算止盈数量。同日多档合并为一单。止盈后跟踪入场以来已收盘日线的最高价。任一卖出信号出现时，本轮均不开新仓。
4. 亏损限额以策略初始资金和策略已实现盈亏计算，按 UTC 日和周一开始的自然周重置。回测每天只决策一次，开盘时当日已实现盈亏通常为零，单日限额无法在回测中触发盘中保护。

## 自动下单

### 先预览

```powershell
python friestrader.py init
python friestrader.py config
python friestrader.py auto
```

预览使用 `config.json` 中的 `spot.auto` 和对应环境的策略账本。全新安装时，下表各项取自[现货交易模板](../templates/auto.example.json)。预览不会查询私人账户、检查密钥权限或写订单。若未持仓交易对的日线不足 364 天，程序会提示并跳过该交易对。缺少持仓所需行情时会中止，不跨环境补价。

| 本地配置项 | 初始值 | 含义 |
| --- | --- | --- |
| `enabled` | `false` | 关闭提交，开启后仍需传 `--submit` 和对应网络 |
| `network` | `demo` | 公开行情与提交目标共用，主网为 `mainnet` |
| `symbols` | BTCUSDT、ETHUSDT | 非空数组限定为列出的自选标的。`[]` 跟随 `spot.risk_rules.universe.symbols` 的全部自选，含后续新增标的。停用提交请将 `enabled` 设为 `false` |
| `allocation_usdt` | 100 | 策略初始资金，首次提交运行后与账本绑定，不发生资金划转 |
| `max_order_usdt` | 15 | 单笔限价乘数量的上限，买卖都受限 |
| `max_daily_usdt` | 30 | 每个 UTC 日尝试订单的限价名义金额合计上限 |
| `max_orders_per_day` | 4 | 每日尝试单数上限，已拒绝、已取消也计入 |
| `max_spread_bps` | 25 | 买卖价差及提交前有利方向报价变化的允许上限，单位为基点 |

这些值是演示配置。默认 100 USDT 的目标开仓额约 6 USDT，分档卖出可能低于交易所最小金额。价格变化、余额不足、交易所规格或本地上限也可能拦截清仓。程序不会为满足最低金额而放大订单，不会拆单或转入资金。

### 配置 Demo 模拟盘

1. 登录 Bybit 主站，切换到[模拟交易](https://bybit-exchange.github.io/docs/v5/demo)，在模拟账户创建专用 API Key。只开放必要的读取与现货交易权限。避免与手工交易、借款和其他交易机器人共用账户。关闭第三币种手续费抵扣，当前仅能核算基础币和 USDT 手续费。
2. 在 `config.json` 的 `credentials.demo.trading` 中保留 `"BYBIT_NETWORK": "demo"`，填写 `BYBIT_API_KEY`，再填 HMAC 的 `BYBIT_API_SECRET` 或 RSA 的 `BYBIT_API_PRIVATE_KEY_PATH`。RSA 使用至少 2048 位的未加密 PEM。保护好本地文件，Git 忽略规则不提供访问控制。`credentials.demo.readonly` 仅用于余额查询。
3. 核对 `spot.auto` 的资金和限额，保持 `network` 为 `demo`。先看公开预览，确认要模拟下单后才将 `enabled` 改为 `true`。`--submit demo` 提交模拟订单，`--sync demo` 只对账。

```powershell
python friestrader.py auto
python friestrader.py auto --submit demo
python friestrader.py auto --sync demo
```

只有出现符合规则的信号才会提交。首次启用请在交易所界面核对方向、数量、实收费用和本地账本。没有信号时不会为测试而强制下单。

### Demo 现货持续运行

```powershell
python friestrader.py auto --market spot --submit demo --continuous
```

仅限 `--submit demo`，不能与 `--daily` 同用。启动后立即检查，随后每 5 分钟用已收盘日线和最新价格复查，不切换到分钟线。每个 UTC 日，同一现货交易对买卖合计最多尝试一单，所有轮次共用当日笔数与金额额度。当天买入后程序不会再卖出该币种，轮询无法保证止损成交。

程序在前台运行，请保持终端打开、电脑唤醒。运行满 24 小时后仍会继续检查。按 Ctrl+C 停止，停止时不自动卖出持仓。检测到 `AUTO_STOP`、配置变化或订单结果无法确认时，程序也会停止。行情或账户查询遇到可识别的临时网络故障时，程序会在下轮重新检查，不补跑错过的轮次。

### 主网与定时运行

**主网会真实买卖，存在资金损失风险。** 停止模拟交易进程，使用独立主网账户与专用交易凭据。在 `credentials.mainnet.trading` 填写主网凭据，保留 `"BYBIT_NETWORK": "mainnet"`。将 `spot.auto.network` 设为 `"mainnet"` 并明确启用 `spot.auto.enabled`。核对 `python friestrader.py auto` 输出。单次实盘命令为 `python friestrader.py auto --submit mainnet`。切换环境时不要混用密钥。

在提交命令末尾加 `--daily` 可**立即运行一次**，随后保持进程在前台，每天 UTC 00:01（北京时间 08:01）再运行。不会安装系统服务，关闭终端、关机或报错退出后不会自动恢复。睡眠期间错过的历史日期不会补单。单次提交和 `--daily` 在同一网络每个 UTC 日最多执行一轮，每个交易对最多尝试一单。无信号或订单被限额拦截也可能用完当日轮次。

### 停止和对账

- 按 Ctrl+C 停止进程，或在另一个终端执行 `New-Item -ItemType File -Path .friestrader/AUTO_STOP` 阻止后续提交。等待期间每 30 秒检查一次，提交前也会复查。已发送的订单仍可能成交。恢复前检查未决订单、确认没有其他进程，再移除自己创建的停机标记并重启。
- 使用 [Bybit 现货限价 IOC](https://bybit-exchange.github.io/docs/v5/order/create-order)，未成交部分取消。主网买入前检查[不含借款的可用额](https://bybit-exchange.github.io/docs/v5/order/spot-borrow-quota)。Demo 使用[钱包余额](https://bybit-exchange.github.io/docs/v5/account/wallet-balance)保守估算可用自有 USDT，扣除冻结、保证金和赠金，用账户可用额折算值封顶。借款、利息或必要数据缺失会阻止买入。两个环境卖出前均检查基础币钱包余额、负债和冻结量。
- `.friestrader/auto-demo.json` 与 `.friestrader/auto-mainnet.json` 分别保存订单、密钥指纹和初始资金。发送前先保存 `Pending`，收到回执后再查成交。若超时、费用无法解析或成交状态不明，停止后续下单，保留原订单号，**不会重发**。Demo 订单仅保留 7 天，请尽快执行 `python friestrader.py auto --sync demo`，主网使用 `python friestrader.py auto --sync mainnet`。对账在停机或禁用状态也可用，仅查订单和更新本地记录。
- 使用[当前订单接口](https://bybit-exchange.github.io/docs/v5/order/open-order)和[历史订单接口](https://bybit-exchange.github.io/docs/v5/order/order-list)核对。部分取消和拒绝记录的历史查询窗口仅 24 小时。查不到订单无法证明未成交，请用 `orderLinkId` 到交易所核实。未解决时继续停机，不要删除账本或重复提交。
- 策略只管理本账本确认的成交，不接管既有持仓，不同步手工交易。分档止盈单有成交即记该档已触发，小于交易数量步长的尾差留在交易所。请备份账本。密钥、资金分配或账户发生变化时，先停机并人工对账。不要共用多份项目副本操作同一账户。
