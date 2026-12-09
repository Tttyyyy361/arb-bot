# Lighter（Robinhood Chain）↔ Entropy 价差对冲机器人

两家交易所上**同一个合约**价格偶尔会拉开。拉开时：**价格高的那边开空、价格低的那边开多**（两条腿同时发），
等价差回到正常水平，两边同时平掉，赚中间这一小段。两条腿数量相等、方向相反，不赌涨跌。

- **Lighter**：<https://robinhoodchain.lighter.xyz>（Lighter 在 Robinhood Chain 上的部署，USDG 保证金，标准账户吃单 0 手续费）
- **Entropy**：<https://entropy.io/trade>（它自己的交易所 = Hyperliquid 的 HIP-3 子交易所 `io`，USDC 保证金，下单接口就是 Hyperliquid 的接口）

策略公式、手续费口径、两家接口的用法来自 [a3165458/arb-bot](https://github.com/a3165458/arb-bot) 的「跨场所价差监控与自动交易」
（`rh_spread` / `rh_auto`、`hyperliquid_broker`、`lighter_broker`），这里只做 Lighter RH ↔ Entropy 这一对，
写成一个独立的 Python 脚本。上游仓库里有什么见 [docs/UPSTREAM.md](docs/UPSTREAM.md)。

> ⚠️ 实盘会用你的真钱下单。先纸面跑、小金额起步。程序可能有 bug，交易所规则随时会变，盈亏自负。
> 私钥只放在你自己服务器的 `config.yaml`（已在 `.gitignore` 里），不要提交、不要发给任何人。

---

## 先看结论（2026-12-09 实测）

| 项目 | 实测 |
| --- | --- |
| 两家同名、能配对的合约 | 9 个：AAPL、CRCL、GOOGL、INTC、META、MU、NVDA、SNDK、SOXL（`python main.py pairs` 看当前的）。**LIT 在 Entropy（io）上没有**；Hyperliquid 主站有 LIT，把 `hyperliquid.dexes` 配成 `[io, main]` 能配上，但那是 Hyperliquid 主站的量，不是 Entropy 的，手续费也贵（单边 0.045%，来回 9bp） |
| 手续费（单边） | Entropy 0.009%（HIP-3 吃单 0.09% × growth mode 0.1）；Lighter 0。**开平一个来回共 1.8bp** |
| Entropy 行情推送延迟 | 本机收到时刻 − 交易所时间戳：**P50 约 220ms、P90 约 320ms**；Lighter P50 约 5ms |
| 下单往返（本机 → 交易所，被拒的探测单） | Entropy 约 16～34ms；Lighter sendTx 约 20～32ms（标准账户另有约 300ms 的固定撮合延迟，上游实测） |
| 一个来回的总成本 | **两家点差之和 + 1.8bp**。盘前实测：NVDA 约 4bp、AAPL 约 5.5bp、SNDK 约 7.6bp、GOOGL / META 约 8.5bp、MU / CRCL 约 11.5bp、INTC 约 18bp、SOXL 约 28bp |
| 基差波动 | 盘前 σ 多数只有 1～2.5bp |
| 5ms 同步窗口下的样本数 | 每个合约每分钟：NVDA / SNDK 约 21 个，CRCL / MU 约 7～8 个，META / SOXL 约 5 个，GOOGL / INTC 约 3 个，AAPL 约 1 个 |

纸面实跑（盘前，真实行情 + 模拟延迟，每条腿 50 美元）：

| 配置 | 时长 | 同步样本 | 过门槛 | 其中滞后假信号 | 完成来回 | 净利 | 每家成交额 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 默认（预计净赚 ≥ 1bp 才开） | 24.5 分钟，9 个合约 | 1832 | 4 | 4 | 0 | 0 | 0 |
| 放宽（预计每个来回亏 6bp 以内就开，亏 5bp 以内就平） | 12.8 分钟，5 个合约 | 752 | 261 | 24 | 18 | −0.4157 美元（价差 −0.2539，手续费 0.1618） | 约 1947 美元 |

**大白话**：两条腿都吃单的话，价差得比「两家点差 + 手续费」还大才有得赚。盘前价差波动只有 1～2bp，成本要 4bp 起，
所以默认门槛下**不出单**（24 分钟里过门槛的 4 次全是 Entropy 行情滞后造成的假信号，被拦掉了）。
想要成交量就得把门槛调成负数：上面放宽的那一份，每刷 1 万美元成交额（每家）大约花 2～3 美元
（表里的净利只算已平仓的 18 笔；结束时还有 3 笔挂着没回归、没平，也占着 `max_open` 的名额）。
盘中点差和波动都不一样，以你自己纸面跑出来的数为准。纸面不等于实盘。

**关于积分 / 奖励**（两家官方文档，2026-12-09 读的）：

Lighter RH（docs.lighter.xyz → Programs → Lighter on Robinhood Chain Points）：
- 实时积分看成交量、持仓、付的手续费等；每周五另发一次周积分。
- **标准账户对标准账户的成交不给分。**（0 手续费的标准账户，吃到的对手也是标准账户时，这笔不算。）
- Robinhood 钱包手机端下的单有 1～2 倍加成；API 下的单不算手机端。
- 「对冲加成」（周积分 2.5 倍）只认 **Lighter RH ↔ Lighter 主网（Core）** 的对冲，每周只认一个方向。拿 Entropy 对冲不吃这个加成。

Entropy（docs.entropy.io → Referrals and Fees）：
- 文档里**没有积分计划**（全文没有 points / airdrop 字样）。有的是三样：io 市场手续费自返佣、前端手续费返佣、Trading Rewards。
- API 直接下的单算「Exchange volume」，吃自返佣（Tier 1 = Entropy 那一半手续费的 60%），前提是这个地址在 entropy.io 连过钱包、建过账户。
- API 直接下的单**不算**「Frontend volume」。Trading Rewards 只认网页前端下的单（另收 0.05% 前端费），
  而且只有 Entropy Partner 和他们直接推荐的用户能参加。
- 文档写明刷量（wash trading）、对敲、自我推荐会被取消奖励，认定权在平台。本脚本每条腿都是和公开盘口上的别人成交，
  不会自己和自己成交；但对冲刷出来的量平台认不认，脚本保证不了。

---

## 安装

```bash
git clone https://github.com/Tttyyyy361/arb-bot.git lighter-entropy-hedge
cd lighter-entropy-hedge
./install.sh
```

`install.sh` 做四件事：建虚拟环境 `.venv`、装依赖、下载 Lighter 官方签名库并校验 SHA-256、生成 `config.yaml`（纸面模式）。
需要 Linux x86_64 + Python 3.9 以上。

## 纸面跑（不碰钱、不需要任何凭据）

```bash
.venv/bin/python main.py pairs      # 看两家有哪些同名合约、手续费、最小下单额
.venv/bin/python main.py run        # 连真实行情，按真实盘口 + 模拟延迟撮合
```

面板 <http://127.0.0.1:8910/>（远程：`ssh -L 8910:127.0.0.1:8910 你的服务器`）。

跑一阵之后看统计：

```bash
.venv/bin/python main.py stats
```

## 实盘

1. **Entropy**（`config.yaml` 的 `hyperliquid:` 段）
   - `account_address`：你在 Entropy 存钱的钱包地址（**加引号**）。
   - `api_private_key`：到 <https://app.hyperliquid.xyz/API> 用同一个钱包 Generate + Authorize 一个 API 钱包，把它的私钥填进来。
     这把钥匙只能下单，不能提币。
   - 钱要能给 io 这个 dex 用：Hyperliquid 标准账户每个 dex 的保证金是分开的，统一账户各 dex 共用。
     `main.py check` 会把账户模式和 io 里的余额打出来。
2. **Lighter**（`lighter:` 段）—— 用 robinhoodchain.lighter.xyz 那一套，主网的不通用
   - `account_index`、`api_key_index`、`api_private_key`：在 robinhoodchain.lighter.xyz 上建一把 API key 时给出。
     给机器人单独建一把，别和别的程序共用（nonce 是按 key 顺序递增的，两个程序共用会互相顶掉）。
3. 自检（只读，不下单、不改任何设置）：

   ```bash
   .venv/bin/python main.py check
   ```

   它会核对：签名库、Entropy 的 API 钱包是不是授权给了这个账户、Lighter 鉴权通不通、两家余额和现有持仓。
4. 把 `config.yaml` 的 `mode` 改成 `live`，再 `run`。常驻用 `deploy/hedgebot.service`（systemd）。

每笔每家占用保证金约 `order_usd ÷ leverage`（默认 50 ÷ 3 ≈ 17 美元），同时最多 `max_open` 笔。

**第一次上实盘**：`order_usd` 用 15～20，`max_open: 1`，盯着日志看完第一个来回。
实盘下单这条路已经验证到「交易所认我们的签名和请求格式」这一步（用一把没有账户的随机密钥发探测单，两家都按预期拒绝）；
**真实成交之后的确认流程没有真账户，没法在这里测**，第一单请人盯着。

---

## 它怎么判断开 / 平

单位 bp = 0.01%。

**开仓**（`entry.mode: auto`）——对每个合约的每个方向算：

```
开仓可成交价差 = 空腿市价卖出均价 − 多腿市价买入均价          （按下单数量吃盘口，已含开仓穿价）
收敛到 0 净收益 = 开仓可成交价差 − 平仓穿价 − 往返手续费
回到正常净收益 = 收敛到 0 净收益 ∓ 正常基差                  （多 Lighter 空 Entropy 减，反方向加）
```

「正常基差」= 这个合约最近 30 分钟两家中间价之差的中位数。两家经常有长期存在的固定偏差，拿固定偏差当价差去吃，
开仓吃到的那点会在平仓时原样吐回去。所以看的是**相对正常水平偏离了多少**，平仓目标也是回到正常水平，不是回到 0。

`回到正常净收益 ≥ min_net_bp`，并且开仓可成交价差本身 > 0，就开。

**平仓**：按现在的盘口立刻平掉、扣完全部四笔手续费，整笔净利 ≥ `take_profit_bp` 就平。还可以配止损和超时。

**同步**：只有两家最新一条行情的到达时间差 ≤ `sync_ms`（默认 5ms）的那一刻才算同步样本，只在同步样本上判断。

**防假同步**：Entropy 的行情到我们手里时已经是约 0.2 秒前的盘口。到达时间对得再齐，比的也是「Entropy 0.2 秒前」和
「Lighter 现在」。行情一动，Lighter 先到、Entropy 后到，中间这 0.2 秒会凭空多出一个价差，追进去 Entropy 那条腿一定吃亏。
所以信号还必须在「对齐口径」上也成立：Entropy 最新盘口 vs Lighter 在**那个时刻**的盘口（按交易所时间戳回看）。
只在现在的口径成立、对齐口径不成立的，面板上记为「滞后假信号」，不下单。
不想要这一条就把 `strategy.lag_guard` 设成 `false`：只按同步那一刻两边手里的盘口下单（假信号照样计数，方便对比）。

## 下单与异常

- 两条腿**同时发**，都是带限价保护的 IOC。限价 = 信号那一刻盘口吃到的最差一档 ± `ioc_slippage_bp`，
  这只是「最差能接受的价」，成交价是盘口实际吃到的价。信号到发单之间不做任何额外查询。
- 一条腿成交、另一条**明确**没成交：按现在的盘口给缺的那条腿补发，最多 `retry_missing_leg` 次。
- 还是补不上（真单腿）：
  - `on_single_leg: hold`（默认）：**锁住这个合约**，在日志和面板上报出两家的真实持仓，等你手动处理；其它合约照常跑。
    处理好（两边都空仓，或两边对冲）之后在面板点「解锁」，或者等 15 分钟它自己再核对一次。
  - `on_single_leg: unwind`：把多出来的那条腿只减仓平掉。会兑现一笔小亏损（点差 + 手续费），但不留单边敞口。
- **结果不明**（超时、5xx、应答读不懂）：绝不重发、绝不反向。锁住，读两家真实持仓：都空就解锁，对冲好的就接管，对不上就报出来。
  持仓读数会滞后，所以读回的数要和确定的成交记录对得上、并且隔 1.5 秒读两次一样，才拿来用。
- 正常路径不做下单后的验仓。只有启动时、异常时、解锁时才读真实持仓。
- 启动时（实盘）以交易所真实持仓为准：对冲的接着管，台账有交易所没有的丢掉，只有一边有的锁住并报出来。
- 连续 `max_consecutive_failures` 次开仓异常、或当天亏到 `max_daily_loss_usd`：暂停开新仓，已有仓位照常管。
- `Ctrl+C` / `systemctl stop`：等在途的单子有结果再退出。**已有的对冲仓位不会自动平**，下次启动接着管。
- 临时不想开新仓：`touch data/PAUSE`（删掉就恢复），或面板上点「暂停开仓」。

## 调参（`config.yaml`）

| 想要 | 改什么 |
| --- | --- |
| 只做某几个合约 | `symbols: [NVDA, AAPL]` |
| 多出单、认一点成本 | `entry.min_net_bp` 调成负数（比如 `-3` = 预计每个来回亏 3bp 以内就开），`entry.require_positive_spread: false`，`exit.take_profit_bp` 也调成对应的负数，并配上 `exit.max_hold_sec` |
| 不看正常基差，价差过固定值就开 | `entry.mode: fixed` + `entry.fixed_entry_bp` |
| 不留单边敞口 | `execution.on_single_leg: unwind` |
| 同步窗口放宽 | `strategy.sync_ms`（有「防假同步」兜着，放宽到几十毫秒只是样本变多） |
| 关掉防假同步 | `strategy.lag_guard: false` |
| 一条腿没成交时不自动补发 | `execution.retry_missing_leg: 0`（直接按 `on_single_leg` 处理） |
| 只在美股盘中做 | `strategy.trade_sessions: [rth]` |
| 某个合约单独的门槛 / 金额 | `strategy.overrides` |
| Entropy 有自返佣 | `hyperliquid.entropy_self_rebate`（Tier 1 填 `0.6`），只影响手续费估算 |

全部参数和解释都在 `config.example.yaml` 里。

## 数据文件（`data/`）

| 文件 | 内容 |
| --- | --- |
| `trades.csv` | 每个完整来回一行：发现价差、实际成交价差、开仓损耗、四条腿成交价、价差盈亏、手续费、净利、持有时间、平仓原因、两条腿各自的耗时。时间是北京时间 |
| `samples-YYYYMMDD.csv` | 同步价差样本：两家买一卖一、基差、两个方向的开仓价差（现在口径 / 对齐口径）、正常基差、净收益、两家推送延迟 |
| `events.jsonl` | 每次信号、每条腿的下单与结局、异常，完整留痕 |
| `state.json` | 当前持仓、锁、当日盈亏（重启沿用；实盘启动时以交易所为准） |
| `baseline.json` | 正常基差的滚动样本 |

`trades.csv` 里几个容易混的数：
- **发现价差**（`signal_entry_bp`）：信号那一刻按盘口算的可成交价差。
- **实际成交价差**（`fill_entry_bp`）：两条腿真实成交均价之差。
- **开仓损耗**（`open_slip_bp`）= 前者 − 后者，是每单位价格上的差，不是美元。
- **净利**（`net_usd`）：全部成交的现金流（卖出额 − 买入额）− 手续费，按实际成交数量算。
  Entropy 手续费取成交记录里交易所实际扣的；取不到时按费率估，`fee_estimated` = 1。

## 已知边界

- 两条腿都吃单。成本 = 两家点差 + 手续费，价差不够大就没有单。挂单（maker）不在这一版里。
- Entropy 盘口只订了顶档（`bbo`，整本 `l2Book` 要好几秒才推一份）。顶档放不下这笔金额就不出信号，所以 `order_usd` 别太大。
- 没算资金费。两家都是每小时结算，持有几小时以内可以忽略，挂久了要自己看。
- 正常基差是统计量，不保证回归。不回归的仓位会一直拿着，直到止盈 / 止损 / 超时 / 你手动平。
- 美股时段按纽约时间算，不认节假日。
- Entropy 只支持主账户（不支持子账户 / 金库）。
- 纸面成交是「真实盘口 + 模拟延迟」，不等于实盘成交。纸面赚钱不代表实盘赚钱。

## 开发

```bash
.venv/bin/python -m unittest discover -s tests      # 不连网，几秒跑完
```

目录：

```
main.py                    入口：run / pairs / check / stats
hedgebot/
  book.py                  本地盘口、按数量吃单的报价
  markets.py               两家的市场目录、配对、手续费、价格 / 数量取整
  feeds.py                 两家的行情 WebSocket
  baseline.py              正常基差
  strategy.py              信号与盈亏（纯函数）
  engine.py                引擎：同步样本 → 信号 → 双腿下单 → 持仓 → 平仓 → 异常处理
  brokers.py               下单层公共类型 + 纸面券商
  hl_sign.py / hl_broker.py            Entropy（Hyperliquid）签名与下单
  lighter_signer.py / lighter_broker.py Lighter 签名（官方库）与下单
  store.py                 落盘
  web.py                   面板
```

MIT License。
