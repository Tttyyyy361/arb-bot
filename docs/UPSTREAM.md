# 上游 a3165458/arb-bot 里有什么（速查）

上游是一个 Rust 写的跨场所永续合约套利工具（Rust 约 13.6 万行），带看板。这份笔记只记「有哪些套利方法、哪些平台接口」，
以及本项目用到的两家接口的实测细节。读的是 2026-12-09 的 `main`（`79ad8a6`）。

## 一、它做哪几种套利

| 方法 | 赚什么 | 怎么算 | 主要风险 |
| --- | --- | --- | --- |
| **资金费套利** | 两家资金费率的差，按结算周期累积 | 净年化 = (日化费差 − 一次性成本 ÷ 打算持有天数) × 365；假设基差不变 | 基差扩大（无界），靠进场门槛挡 |
| **跨所价差套利** | 两家同一合约的价差收敛，一次性 | 可成交价差 − 平仓穿价 − 往返手续费；假设价差收敛到 0 | 价差不收敛 |
| **价差监控 + 自动交易**（`rh_spread` / `rh_auto`） | 同上，但看的是「相对正常基差偏离了多少」 | 回到正常净收益 = 收敛到 0 净收益 − 正常基差里收不回来的部分 | 正常基差是统计量，不保证回归 |
| **挂单测算**（Binance，只观察） | 一条腿挂单省手续费和点差 | 虚拟挂单，记录成交后 0.3 / 1 / 5 秒的对冲结果 | 逆向选择：最容易成交的时候正是价格穿过你的时候 |

**本项目用的是第三种**，只做 Lighter RH ↔ Entropy 一对。

成本模型只有四项：资金费（按天）、手续费（一次性，两腿各开平一次共 4 笔）、穿价（一次性，= 两家点差之和）、基差变化。
几条写在上游里的教训，这里照做了：

- 价差用**可成交价差**（空腿买一 − 多腿卖一，按数量吃盘口），不是两家标记价的差。盘口一宽，标记价差为正、实际开仓为负是常态。
- 盘口深度不够这笔金额时，结果是「没有」，不是把滑点当 0。
- 「报了 0」和「没报」严格区分：Lighter 的吃单费率真值就是 0；Entropy 某个合约读不到费率倍数就不配对，不猜。
- 同名不等于同一资产：两家参考价差太多的不配对（`io:OAI` 和 Lighter 的 `OPENAI` 实测差 5%，不配）。
- 交易所没有原子双腿。单腿是必然会遇到的事，要有明确的处理，不能假装不会发生。
- 下单回包「收下了」不是成交；结果不明（超时 / 5xx）绝不重发。

和上游**不一样**的地方：

| | 上游 | 本项目 |
| --- | --- | --- |
| 仓位 | 每个合约一笔 | 一次只做一个合约，按「单」叠：最多 N 单，到上限只平不开 |
| 两条腿的顺序 | 先下一条，成交后按「保本价」下第二条，第二条吃不到就回滚第一条 | 默认先发 Entropy，按它**实际成交的量**再发 Lighter（都是带限价保护的 IOC）；也可以配成两条腿同时发 |
| 单腿处理 | 回滚（反向平掉已成交的腿） | **整个程序停下**，报出两家真实持仓等人处理，人处理好后点「重新核对」。不补单、不反向 |
| 正常基差 | 7 天的中位数（按美股时段分开） | 最近 1000 个样本（约 8 分钟）的滚动中位数 |
| 同步 | （没有到达时间对齐这一条） | 两家到达时间差 ≤ 5ms 才算样本，外加按交易所时间戳的对齐核对 |
| 下单前复核 | 建仓前按实时盘口再算一遍，不够保本线就一张单都不下 | 不发请求去查；只用本地已有的数检查（深度、行情是否新鲜、nonce、限频额度、保证金、合约是否停了） |
| 配置 | 配置文件 + 看板 | 全部在网页面板上（凭据、参数、启停、重新核对） |

## 二、它接了哪些平台

行情连接器（只读，`crates/venues/src/`）：Arcus、Aster、Binance、Bitget、Bybit、Gate、Hyperliquid（主站 / xyz / io，io = Entropy）、
Lighter（主网 / RH）、MEXC、OKX、Ourbit、Variational；另有 Ondo、PopDEX。

实盘下单（`crates/exec/src/*_broker.rs`，Ourbit、Variational、Ondo、PopDEX 没有）：

| 平台 | 签名方式 | 备注 |
| --- | --- | --- |
| Hyperliquid 主站 / xyz / io | MessagePack + EIP-712，API 钱包私钥 | 三个 dex 共用一把钥匙，保证金各算各的 |
| Lighter 主网 / Lighter-RH | 官方 `lighter-go` 签名动态库 | 两套账户、两套 key；RH 的链 ID 是 466324 |
| Arcus | Ed25519 API Signing Key | 永续还在白名单内测 |
| Binance（U 本位 / 统一账户）、Bybit v5、OKX v5、Bitget（v2 / UTA）、Gate、MEXC、Aster | HMAC-SHA256 系 | 各有账户模式前提（单向持仓等） |

## 三、本项目用到的两家接口（都实测过）

### Entropy = Hyperliquid 的 HIP-3 dex `io`

| 用途 | 接口 |
| --- | --- |
| 市场列表、精度、最大杠杆、费率倍数、growth mode | `POST https://api.hyperliquid.xyz/info` `{"type":"metaAndAssetCtxs","dex":"io"}` |
| dex 序号（算资产编号用） | `{"type":"perpDexs"}`：`io` 排第 10 → 资产编号 = 100000 + 10 × 10000 + 合约在 meta 里的下标（NVDA = 200014） |
| 行情 | `wss://api.hyperliquid.xyz/ws`，订阅 `{"type":"bbo","coin":"io:NVDA"}`（买一卖一变化就推，只有顶档）。订阅后不会立刻推当前值，用一次 `post` 请求取 `l2Book` 做初值。心跳 `{"method":"ping"}` |
| 下单 / 改杠杆 | `POST https://api.hyperliquid.xyz/exchange`，body `{action, nonce, signature, vaultAddress:null}` |
| 账户 | `clearinghouseState`（带 `dex`）持仓；`userAbstraction` 账户模式；`userRole` 查某地址是不是谁的 API 钱包；`activeAssetData` 某合约当前杠杆；`userFillsByTime` 成交明细与实际手续费；`userFees` 账户费率 |

- 下单 action（键顺序是签名的一部分）：`{"type":"order","orders":[{"a":资产编号,"b":是否买,"p":"价格","s":"数量","r":只减仓,"t":{"limit":{"tif":"Ioc"}},"c":"0x…cloid"}],"grouping":"na"}`
- 签名：action 用 MessagePack 编码 + nonce（8 字节大端）+ `0x00` → keccak256 → 放进 `Agent{source:"a", connectionId}` 做 EIP-712
  （domain：`Exchange` / `1` / chainId 1337 / 零地址）。价格、数量字符串不能有多余的 0（交易所按解析后的数重算哈希）。
- 价格规则：最多 5 位有效数字、最多 (6 − szDecimals) 位小数；最小名义 10 美元。
- 回包：`{"status":"ok","response":{"type":"order","data":{"statuses":[…]}}}`，其中
  `{"filled":{"totalSz","avgPx","oid"}}` = 成交（totalSz 小于下单量就是只成交了一部分）；
  `{"error":"Order could not immediately match…"}` = 一点没成交；其它 `error` = 被拒。
  顶层 `{"status":"err","response":"…"}` = 处理前被拒（比如 API 钱包没授权）。
- 手续费：吃单基础档 0.045% × HIP-3 倍数 2 × growth mode 0.1 = **0.009%**（io 现在在交易的 22 个合约都开着 growth mode）。
  Entropy 自返佣只对 io、按它那一半份额返：× (1 − 返佣 ÷ 2)。
- 保证金：标准账户每个 dex 分开，io 用 USDC（`meta` 里 `collateralToken` = 0）；io 上大多数合约只允许逐仓。
- 某个合约的总持仓量到上限时不收新开仓单：`{"type":"perpsAtOpenInterestCap","dex":"io"}` 列出现在到上限的合约。
- 实测（2026-12-09）：`bbo` 到达时刻比消息里的交易所时间戳晚 P50 约 220ms；下单往返约 17～28ms。

### Lighter（Robinhood Chain 部署）

| 用途 | 接口 |
| --- | --- |
| 市场列表、精度、最小下单量、费率、最大杠杆 | `GET https://api.rh.lighter.xyz/api/v1/orderBookDetails` |
| 行情 | `wss://api.rh.lighter.xyz/stream`，订阅 `{"type":"subscribe","channel":"order_book/{market_id}"}`：先给整本快照，之后约 50ms 一批增量（size 0 = 删档），`begin_nonce` 要接上一条的 `nonce`。2 分钟内要发一帧（`{"type":"ping"}`） |
| 自己的成交推送 | 同一个 WS，`account_all_trades/{账户序号}`，**公开频道不用鉴权**，带客户订单号 |
| nonce | `GET /api/v1/nextNonce?account_index=&api_key_index=`（公开） |
| 下单 / 改杠杆 | `POST /api/v1/sendTx`，表单 `tx_type` + `tx_info`（都由官方签名库给出）。下单 tx_type = 14，改杠杆 = 20 |
| 账户 | `GET /api/v1/account?by=index&value=`（公开）：余额、各合约持仓（`sign` × `position`）、保证金模式 |
| 订单终态 | `GET /api/v1/accountOrders?account_index=&client_order_indexes=`（要鉴权，请求头 `Authorization: <token>`） |
| 账户费率 | `GET /api/v1/accountLimits?account_index=`（要鉴权）：`current_taker_fee_tick`，百万分之一为单位 |

- 签名只能用官方库 `lighter-signer-linux-amd64.so`（elliottech/lighter-go 的 release）。本项目固定 v1.0.16 的 SHA-256；
  2026-12-04 起新建的 API key 是 ECDSA 的，v1.0.10 只认老的 Schnorr key。
- 下单整数：数量 × 10^size_decimals、价格 × 10^price_decimals；`is_ask = 1` 是卖。IOC：`orderType 0`、`timeInForce 0`、`orderExpiry 0`。
- `sendTx` 回 `code: 200` 只表示 API 收下了，不是成交。标准账户（0 手续费）的吃单在这之后约 0.3 秒才撮合；
  成交推送在撮合后几十毫秒到；`accountOrders` 要再过约 1 秒才查得到。
- 订单状态：`filled`、`canceled`、`canceled-*`（如 `canceled-not-enough-liquidity`、`canceled-margin-not-allowed`）。
- 限频（官方文档 Rate Limits → Lighter on Robinhood Chain）：标准账户**所有 REST 请求加起来每分钟 60 个**（`sendTx` 也算在里面，
  建一条 WebSocket 连接也算一个），下单类交易每分钟 40 笔；按 IP 和账户两头算。被限时回 HTTP 429 或业务码 23000。
  行情不要用 REST 轮询。对冲的那条腿要是被 429 就成了单腿，所以本项目在本地记账，额度不够就不发这一对单。
- 账户档位（官方文档 Account Types）：标准账户吃单 0 手续费、撮合延迟 300ms；Plus 0.015%、300ms；Premium 吃单 0.035%、140ms。
- `orderBookDetails` 里每个合约有 `status`、`is_frozen`、`market_config.force_reduce_only`、`open_interest` / `open_interest_limit`、
  `market_config.market_margin_mode`（1 = 只允许逐仓）：下单会不会被拒，事先看得出来。RWA 合约 24 小时都能交易。
- 实测（2026-12-09）：盘口推送延迟 P50 约 6ms；`sendTx` 往返约 32ms。
