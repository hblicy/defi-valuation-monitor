# 链上估值

核心 DeFi 标的为 HYPE、UNI、AAVE、LDO、SKY 和 JUP，同时跟踪 BNB 和 PENDLE。看板按流通市值降序排列，支持近一年／全部分位、币种详情、历史图表和 CSV 导出。

## 本地运行

需要 Python 3.10 或以上，无需安装额外依赖。在项目目录运行。

```powershell
python -B server.py
```

打开 [协议估值总览](http://127.0.0.1:8765/pe-list.html)。点击币种进入详情，点击「刷新数据」查询 CoinGecko、DefiLlama 和 Sky 回购数据。服务监听本机回环地址。

项目自带 2026-11-23 抓取的快照，日线截至 2026-11-22 UTC。联网刷新会读取报价、近 365 日收盘行情和已发布的逐日收入。首次刷新按新口径重算可用历史，沿用旧缓存里的收盘价和市值作为历史输入。结果写入 `data/cache-v2.json`。启动优先读取含新版估值的有效快照。只有旧缓存时，完整的同口径逐日收入可用于离线重算；旧版 UNI 保存的是协议收入，首次重算前显示已有报价。上游漏报的日期使用同口径缓存实测记录，仍缺数据的窗口不参与估值。全部更新失败时保留原缓存和更新时间，页面可展开查看数据源错误。刷新冷却 90 秒，刷新中的请求会立即收到状态。

分位、P20/P50/P80、信号、图表和 CSV 都基于同一口径的历史倍数。选定区间内少于 30 个有效日时，只展示当前倍数及已有数据。CSV 导出范围跟随详情图表，AAVE、SKY 和 JUP 另含 30 日和 90 日年化数据。

LDO、SKY 和 JUP 的估值历史在首次联网刷新时生成。

CoinGecko 的报价与日线请求会间隔发送，刷新通常需要十几秒，遇到上游限流重试时会更久。

## 数据口径

新增标的须有可核验的持有人收入（Holders Revenue）历史。

- HYPE 和 PENDLE 使用 DefiLlama 的近 365 日持有人收入（`dailyHoldersRevenue`）。PENDLE 历史沿用数据源对各阶段持有人回馈的归类。
- UNI 使用 DefiLlama 的持有人收入，按连续 90 日费用销毁价值乘 `365 / 90` 年化。窗口从 2025-12-29 费用开关生效后开始。数据源的费用销毁口径排除一次性金库销毁。
- BNB 是销毁价值倍数，分母为最近四笔已完成的季度 Auto-Burn 折合美元，加近 365 日的 BEP-95 Gas 销毁。季度销毁估值沿用 BNBBurn 季度中位价，发生日取链上 UTC 日期。超过 110 天无新季度销毁时提示更新记录。新季度销毁发生后更新 `bnb-burns.json`。
- AAVE 主倍数使用近 365 日 DAO 协议收入（`dailyRevenue`）。详情提供 30 日与 90 日年化收入作为对照。回馈率使用 `dailyHoldersRevenue` 除以同窗口协议收入。
- LDO 使用近 365 日 Lido DAO 回购前收入（`dailyRevenue`），计入运营商分成和返利扣减后的每日净额。回购率使用同期实际 LDO 回购额（`dailyHoldersRevenue`）除以该期间的回购前收入。[DefiLlama 的 Lido 数据口径](https://github.com/DefiLlama/dimension-adapters/blob/master/fees/lido.ts)
- SKY 使用近 365 日实际支付的 USDS 回购金额，按 1 USDS 折合 1 美元计值。回购日线来自 Sky 官方面板，请求最近 800 天以覆盖历史估值。每日汇总冲突时视为缺日，可用同口径缓存补齐。回购率按同期实际回购额除以 DefiLlama 的 Sky 协议收入计算。[Sky 官方回购汇总](https://financial.skyeco.com/buybacks)
- JUP 使用近 365 日实际回购额，取 DefiLlama 在 Jupiter Aggregator 记录的 Litterbox 回购。回购率按同期实际回购额除以 Jupiter 整体协议收入计算。[DefiLlama 的 JUP 回购口径](https://defillama.com/protocol/jupiter-aggregator)
- 流通倍数优先使用 CoinGecko 实时报价中的流通市值。若实时报价缺少有效市值，按收盘时的隐含流通供应量与实时价格估算。适用的 FDV 倍数使用 CoinGecko 的完全稀释估值。
- 30 日涨跌幅以最近收盘数据日往前第 30 天为基准。该日缺失时使用第 31 或 32 天最近的有效记录，再早时显示 `—`。

数据来源见 [CoinGecko 日线接口](https://docs.coingecko.com/reference/coins-id-market-chart)、[DefiLlama API](https://api-docs.defillama.com/)、[Pendle 文档](https://docs.pendle.finance/pendle-v2/ProtocolMechanics/Mechanisms/sPENDLE)、[Uniswap 费用开关执行记录](https://gov.uniswap.org/t/executed-unification-proposal/25881)、[BNB Chain 销毁追踪](https://www.bnbchain.org/en/blog/tracking-bnb-burn)、[BNBBurn 季度接口](https://www.bnbburn.info/api/getQuarterBurns) 和 [Aave 暂停回购提案](https://governance.aave.com/t/arfc-pause-aave-buybacks/24686)。

## 验证与维护

```powershell
python -B -m unittest -v
node --check web/app.js
node --test test/test_web.cjs
```

需要重新生成离线快照时，运行 `python -B server.py --fetch`。数据源全部更新成功后才会写入新快照。已经运行的服务可重启加载新快照。
