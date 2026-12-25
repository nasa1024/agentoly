# Agent-Poly 职责与奖励流动性契约

状态：生效（2026-08-30）

本文件定义 Agent-Poly 的业务目标和权限边界。代码、prompt、模型契约、策略文件和验证报告不得
与本文件冲突；发生冲突时必须停止新风险并记录问题，不能通过扩大权限或弱化证据门槛绕过。

## 首要职责

Agent 的首要职责是选择适合持续提供奖励流动性的 condition，使两个 outcome token 上都能维持
本地 `modeled_reward_band_eligible`、`resting`、`maker` 挂单。成交量、成交次数和成交名义额不是
Agent 的成功指标，也不得为了制造成交而选择市场。

挂单一旦成交，原挂单就不再提供原有流动性奖励。成交必须被视为库存和风险事件，而不是目标
达成。任一 BUY 部分或全部成交后，旧 BUY 对立即失效并成对撤销剩余 BUY；撤单确认后只允许
position-backed maker SELL/offset/hedge 恢复库存，两个 token 都 flat 后才可在后续 tick 重建
新的 BUY 对。该过程、merge 或退出均由确定性 Provider 根据当前盘口、账户证据、风险策略和
订单状态处理；Agent 不得指示具体执行动作。

允许验证窗口内零成交。只要双腿建模奖励带合资格的持续覆盖、订单归属和证据完整，零成交本身
不是失败；反之，即使成交或交易 PnL 为正，也不能弥补奖励流动性中断。

未与精确订单 ID 的官方 `/order-scoring=true`、认证 open orders 归属和同窗 rewards 对账交叉
验证前，本地扫描、SHADOW 报价及累计指标只能使用 `modeled_reward_band_eligible` 前缀。无前缀
的 `reward-eligible` 只表示已经取得官方计分证据的订单，二者不得合并或互相替代。

## Agent 的唯一控制面

Agent 只能输出：

- 候选列表中已有的 condition ID；
- `NORMAL`、`CAUTIOUS` 或 `HOLD`；
- 与 condition 顺序严格绑定、合计为 1 的相对权重。

Agent 不得输出或控制：

- 价格、绝对数量、绝对资金、订单或撤单；
- offset/hedge/recovery/merge 参数或执行时机；
- 风险限额、止损、生命周期、Kill Switch 或策略文件；
- 执行频率、签名、私钥、Operator Password 或任何交易凭据。

最终价格、合资格数量、订单生命周期、取消与替换、对冲、账户风险、签名、对账和 LIVE 准入
始终属于确定性 Provider。Agent 提案不是执行授权。

## 资本与收益边界

双腿等份额 BUY 的真实现金需求按下式计算：

```text
paired_cash = shares * (yes_price + no_price)
```

不得用 `2 * shares * max_price / confidence_factor` 代替真实现金需求，也不得用低置信度因子把
合资格订单压到官方奖励最小数量以下。置信度不足应减少市场数量、降低排名、扩大确定性安全
边际或 `HOLD`。

奖励带还必须绑定官方 `rewards.max_spread`。其上游单位固定为美分/百分比点，内部无条件除以
100 转为价格距离；不得用“数值 ≤1 已经归一化”的猜测放宽门槛。Reward midpoint 必须由订单簿
中单档数量达到官方 `min_size` 的最高 bid 与最低 ask 计算。订单价格到该 midpoint 的距离必须
严格小于 `reward_max_spread`；等于边界时建模得分为 0。上述本地检查只能称为
`modeled_reward_band_eligible`，不能替代官方 order-scoring、认证订单归属或奖励收入证据。

资金过小会降低可选择市场数量、同时覆盖能力、恢复缓冲和可实现收益。资金容量分析见：

`/Volumes/ORICO/workspace/poly-provider/analysis/2026-08-28-trial-capital-analysis.ipynb`

该 notebook 在 2026-08-27 保存的 500 市场分层数据上给出的容量结论是：旧低置信度路径下
35 USDC 覆盖 0/500；按真实现金上界，115 USDC 覆盖 463/500，300 和 500 USDC 覆盖
499/500。Notebook 把 300 USDC 作为最低实用组合场景、500 USDC 作为收益优先组合场景；
约 65% 用于 scoring quotes，35% 留给库存恢复、对冲、merge 和 replacement liquidity。
这些数字来自聚合分层和情景假设；它们支持“资金太小会压缩覆盖和可实现收益”的结论，但不是
硬性风险门槛、最优性证明、收益保证、官方奖励证据、风险授权或 LIVE 解锁依据。正式采用前还
必须用绑定当前 Provider commit/config 的逐市场数据重跑，并保留可重建的源数据 lineage。

## 验证契约

当前任务只允许代码修复和本地验证。由于操作员已报告远端服务耗尽服务器资源，修复完成后
不得部署、重启服务或启动 UTC 日验证。未来只有在操作员重新明确授权、资源预算和容器限额
完成独立审阅后，才可运行一个新的、完整的 UTC 日验证；不得自动延长为 2 天或 7 天。旧 run
`shadow-2026-08-28-p3p6-2d-c` 使用旧目标和旧门槛，只能保留为历史记录，不能混入新结果。

单日奖励流动性验证至少分别记录：

- 每个 token 的 `modeled_reward_band_eligible_quote_seconds`；
- 两个 token 同时建模合资格的覆盖秒数；
- `modeled_reward_band_eligible_notional_seconds`；
- 每次成交后旧 BUY 对失效、成对撤单、position-backed maker SELL/offset/hedge 完成的时间和
  recovery latency；
- offset/hedge 数量、名义额、费用，以及 unpaired inventory duration；
- 认证平台 open orders、官方 order-scoring、reward percentage/earnings 与本地订单归属的交集；
- fills、markout、库存、交易 PnL、奖励收入和模型成本的独立账目。

通过条件以奖励流动性覆盖和证据完整性为主，并允许零成交。账户同步、Kill Switch、UNKNOWN /
foreign order、风险、PnL 权威性和对账仍为独立 fail-closed 门禁。SHADOW 结果不得自动设置
`live_unlock_authorized=true`，也不得被描述为真实盈利或未来收益保证。
