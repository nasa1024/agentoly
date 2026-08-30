# Provider 问题记录（只读、待修复）

更新时间：2026-08-30（Asia/Shanghai）

这份记录只描述本次审查在 `poly-provider` 侧发现、但当前工作范围不允许修改的问题。文件属于
`agent-poly`；本次没有修改 `/Volumes/ORICO/workspace/poly-provider/` 的任何文件，也没有在
Provider 上部署、重启或启动新的验证运行。问题状态以审查时读取到的代码为准，行号以后续
Provider 提交为准可能漂移。

## 证据基线与边界

- 初始 Provider 只读审查基线：分支 `codex/review-reward-plan-p3-p6`，HEAD
  `065ecd6d4ea5bce60251b7055d57e717e5c36f15`（2026-08-28）。工作树当时仍有用户文件
  `DEPLOYED_RELEASE` 的修改，以及未跟踪的 `CODEX_HANDOFF.md` 和 `analysis/`。
- 2026-08-30 再次只读核验时，Provider 已位于 `codex/fix-trial-pool-liveness`，HEAD
  `3019ddd3e7cf90a5780ebed3979b204a730990db`，且仍有多项已跟踪文件修改和未跟踪的
  `analysis/`。这说明外部仓库在并行变化；本记录不会把任一工作树状态当作已部署版本，也不会
  对这些外部修改归属或完成度作推断。
- 资金容量证据：
  [`/Volumes/ORICO/workspace/poly-provider/analysis/2026-08-28-trial-capital-analysis.ipynb`](/Volumes/ORICO/workspace/poly-provider/analysis/2026-08-28-trial-capital-analysis.ipynb)，
  SHA-256 为
  `c9102d45e1f14314558411f5ffd5cd34c719ec9095783e36e02afb2e0c6e4999`。Notebook 使用
  2026-08-27 保存的 500 个高奖励市场聚合分层；网络受限时没有伪造更新的逐行快照。其保存
  输出的核心算术已独立复算，但代码单元对当前 Provider HEAD 的旧默认值断言会失败；详见
  P-006。
- SHADOW 不是收益或 LIVE 授权证据：Provider 的验证结果固定输出 `reward_usdc = "0"`，
  且 `live_unlock_authorized = false`（`backend/services/shadow_profit_validation.py:5014-5026`；
  `docs/shadow-profit-validation.md:25-28,64-71`）。下面的“验证”建议不会改变这条边界。
- 凭据、Provider URL、API key 和服务器运行信息不写入本文件。

## 问题清单

### P-001：奖励流动性优先的目标没有贯穿 Agent→Provider 合同

**状态：开放；跨仓库契约问题（不能在本次 Provider 禁止修改范围内解决）。**

**现象与证据**

- 当前 Provider/Agent 发布接口只承载已选 condition、模式和相对权重；`README.md:46-58`
  明确说明本地 SHADOW 还不消费 Provider 的 `NORMAL/CAUTIOUS` 权重，Provider 也不会接收
  价格、绝对数量、撤单、风控限额或私钥。这种窄合同没有“维持双腿 reward-eligible resting
  maker liquidity、允许零成交”的验收语义。
- Provider 的阶段观测字段主要是 `paired_buy_verified`、`paired_order_cycle_count`、
  `minimum_scoring_size_met` 和订单/奖励 API 观测次数
  （`scripts/staged_live_verification.py:94-153`），不能表达“成交后原挂单消失，必须尽快
  成对撤销剩余 BUY、以 position-backed maker SELL/offset/hedge 恢复库存、双 token flat 后再
  重建新 BUY 对”的首要职责。
- Agent 侧当前也不能把 Provider 的 `APPLIED` 当成奖励覆盖证明：
  `agent-poly/src/agent_poly/adapters/poly_provider.py:376-413` 对 `tick.tokens` 只验证每个
  RUNNING `strategy_id` 至少出现一次，不要求两个 token、token/order ID、官方 scoring 资格、
  同时覆盖或成交后恢复。因此这个 response contract 最多证明一次 tick 的策略作用域，不能证明
  双腿奖励流动性。

**影响与阻塞**

如果只按成交数、交易 PnL 或一次 `order-scoring` 观测排序，系统可能在成交后失去原有奖励
流动性，却仍被误判为成功。Agent 的选择边界和 Provider 的确定性执行边界会出现目标错位；
在该契约补齐前，不能声称 Agent→Provider 已完成奖励优先闭环。

**建议验证（由后续 Provider 变更承担）**

把奖励目标写成可机器验证的合同字段：每个 condition 的双 token 同时合资格、持续挂单的时间、
成交后 recovery/offset/hedge 的确定性处理，以及零成交时仍可通过的流动性条件。Agent 仍只能
选择 condition、模式和相对权重；所有价格、数量、撤单、风险和签名继续由 Provider 决定。
同时升级 Provider 响应和 Agent 的 fail-closed 解析器；在双方合同一起部署前，`APPLIED` 不得
标记为 Agent→Provider 奖励验证成功。

### P-002：验证门禁仍以“两天 + 成交 + 交易回报”为中心，不符合新的单日奖励验证语义

**状态：开放；阻塞下一次单日验证。**

**现象与证据**

- 通用 LIVE 历史窗口默认仍为两天：`backend/app/settings.py:12,1288-1296` 的
  `LIVE_PROFITABILITY_HISTORY_DAYS = 2`。
- SHADOW 配置要求正数 `required_days`，并把 `min_daily_fills`、
  `min_daily_filled_notional_fraction`、`min_daily_trading_return_fraction`、
  `min_rolling_fills` 固定纳入校验（`backend/services/shadow_profit_validation.py:170-187,229-295`）。
  条件级策略还拒绝低于安全下限的成交/回报门槛
  （`backend/services/condition_profitability.py:158-199`）。
- 汇总门禁逐日拒绝 `fills < 1`、成交名义额不足起始资金的 10%、交易回报低于 `0.0001`，
  并要求滚动至少 30 笔成交；两天及以上还会检查前半段和后半段交易净额
  （`backend/services/shadow_profit_validation.py:4927-5007`）。文档同样把“两天、每天至少
  一笔成交、正交易回报”写成正式 profile（`docs/shadow-profit-validation.md:41-71`）。
- `market_scan.py:190` 的 `CANDIDATE_EVIDENCE_DAYS = 1` 只是候选市场结束时间/证据视界，
  不会把上述收益验证自动改成一天。

**影响与阻塞**

用户要求修复后只观察一个完整 UTC 日，首要指标是双腿奖励流动性；成交可以为零，成交后还要
记录库存和恢复。如果沿用现门禁，合法的“持续挂单、零成交”日会被判失败，反之填充数量或
交易回报可能掩盖流动性中断。因此不能直接复用旧两天 run，也不能仅把环境变量改成 `1`
就宣称语义已经切换。

**建议验证**

后续 Provider 变更应新增独立的 one-UTC-day reward profile：允许零成交，但要求双 token 同时
合资格、连续覆盖和恢复延迟满足阈值；成交/PnL 作为独立的风险与会计报告，不作为奖励流动性
通过条件。保留账户同步、Kill Switch、订单归属、风险和 `live_unlock_authorized=false` 等
独立安全门。

### P-003：现有 SHADOW/阶段证据缺少持续奖励覆盖和成交后恢复指标

**状态：开放；证据不足，不能据此判断奖励收入。**

**现象与证据**

- `ShadowExecutionService` 暴露的是当前/累计聚合量（例如 `eligible_open_orders`、
  `reward_accrual_active`、`expected_reward`），其中 `expected_reward` 被明确标为
  `DISCOVERY_ESTIMATE_UNVERIFIED` 且排除在 PnL 外
  （`backend/services/shadow_execution.py:3283-3310,3490-3509`）。这些字段没有按 token
  记录持续秒数，也没有证明两个 token 在同一时间窗都合资格。
- 日证据输出包含 market/valuation/active coverage、fills、filled notional、交易净额和
  队列完整性（`backend/services/shadow_profit_validation.py:3862-3944`），但没有可验签的
  `reward_eligible_quote_seconds`、`both_token_eligible_seconds` 或
  `reward_eligible_notional_seconds`。
- 阶段脚本能检查 `order_scoring_observation_count` 和官方奖励百分比/收益观测
  （`scripts/staged_live_verification.py:1196-1263`），仍没有成交后的 recovery latency、
  offset/hedge 次数与名义额、或 unpaired inventory duration。

**影响与阻塞**

一次瞬时合资格订单或一次官方 API 观测不能代表全天奖励覆盖。第一腿成交后原挂单不再贡献原
流动性；没有 recovery 和未配对库存时长，就无法判断系统是在赚流动性奖励，还是在累积库存
风险/等待成交。现有 SHADOW 结果最多是运行和模型诊断，不能作为本次单日收益结论。

**建议验证**

后续 recorder/schema 至少按 condition、token、order ID、时间窗记录：

1. `reward_eligible_quote_seconds` 与双腿同时合资格秒数；
2. `reward_eligible_notional_seconds`（按官方 scoring 资格，而非仅 open-order 数量）；
3. 每次成交的 `fill_at`、旧 BUY 对失效、成对撤单、position-backed maker SELL/offset/hedge
   完成时间和 recovery latency；
4. offset/hedge 次数、名义额、费用、结果，以及 `unpaired_inventory_duration`；
5. 由认证订单、官方奖励/百分比和本地订单归属交叉核对，成交收益、奖励收益、库存和净 PnL
   分开落账。

### P-004：资本容量计算在多个 Provider 服务之间不一致，仍会把小资金/低置信度路径判成不可用

**状态：开放；高优先级经济口径问题。**

**现象与证据**

- 初始 `065ecd6` 基线把单 trial 基础目标设为 35 USDC、总 trial 上限设为 115 USDC、单市场
  上限设为 100 USDC（当时的 `backend/app/settings.py:849-867,891-900`；
  `.env.example:160-166`）。当前 `3019ddd` 分支已把相应 Python 默认值改为 0/200/200，说明
  固定 35 USDC 症状可能正在被处理；但外部工作树非干净、跨服务现金不变量及部署状态均未在
  本任务中验证，不能把该分支状态记为已修复或已上线。
- `trial_pool.py:2040-2060` 和 `market_scan.py:3819-3848` 的低置信度门槛使用
  `2 * min_size * partial_fill_buffer * max_price / size_factor`；`quote_optimizer.py:1643-1653`
  再按最贵腿的 `per_side_notional / price` 生成等份额，因而继承了上游 target/divisor 的
  过度保守口径。
- `market_allocator.py:267-285` 另使用 `shares * max(prices) * len(prices)`。这在某些场景可作
  保守上界，但与真实双腿现金占用 `shares * (yes_price + no_price)` 不是同一个可审计不变量；
  多个路径没有共享一份“按实际价格对预留现金”的证明。
- Notebook 的 `tl;dr`/`Results` 以 1.15 倍奖励最小数量和 500 市场快照复算：35 USDC 在现有
  balanced low-confidence 路径覆盖 `0/500`，真实双腿现金上界可覆盖 `333/500`；115 USDC
  真实现金上界覆盖 `463/500`，300 和 500 USDC 各覆盖 `499/500`。Notebook 的操作结论是
  300 USDC 为最低实用组合、500 USDC 为收益优先组合，约 65% 给 scoring quotes、35% 留给
  inventory recovery/对冲/merge/replacement；这只是容量分析，不是收益保证。

**影响与阻塞**

把 35 USDC 当作固定基础目标或继续除以 0.5 低置信度因子，会让本来可以满足奖励最小数量的
市场在筛选阶段被排除，导致无报价、覆盖不足或为了过门槛错误地挤占恢复资金。反过来，简单
提高 `TRIAL_POOL_NOTIONAL` 也不能证明实际现金、库存和替换流动性足够。

**建议验证**

统一所有 allocator/trial/scan/optimizer 的资本证明为逐市场、逐腿的实际预留现金：
`shares * (yes_price + no_price)`，并显式保留 recovery/对冲/merge/replacement reserve。用同一
组 500 市场快照回放 35/115/300/500 USDC 的覆盖、双腿最小数量和库存压力；只有在 A-004 前提
满足且操作员重新明确授权后，才可在一个完整 UTC 日观察真实订单和奖励，不能把容量覆盖率
当作收益率。

### P-005：历史两天 SHADOW run 不能复用为新的单日验证证据

**状态：历史证据失效（不是代码修复）。**

交接审查中记录的旧 run `shadow-2026-08-28-p3p6-2d-c` 使用的是当时的两天验证语义；当前
Provider `analysis/` 目录没有对应的可重新核验逐日结果（只有上述资金 Notebook）。即使旧
run 的 recorder 完整或门禁通过，也无法证明新的奖励优先、允许零成交、单日窗口和成交后
恢复指标。

**建议处理**

Provider 规则、证据 schema 和配置完成变更，且 A-004 前提满足并取得操作员重新明确授权后，
才可创建全新的 run ID 和独立证据卷；从窗口开始前保持同一 commit/config/runtime，跑满一个
完整 UTC 日，记录双腿奖励覆盖、成交后恢复、对冲/库存和官方奖励。旧 run 只保留为历史审计，
不混入新 run 的 rolling verdict。

### P-006：资金 notebook 与当前 Provider 代码不再可完整复现，且缺少逐市场 lineage

**状态：开放；分析证据 caveat，不否定“资金太小限制容量”的方向性结论。**

**现象与证据**

- Notebook 文件 SHA-256 在本轮只读核验前后保持
  `c9102d45e1f14314558411f5ffd5cd34c719ec9095783e36e02afb2e0c6e4999`，本任务没有改动它。
- 顺序执行其代码单元时，会在检查 Provider 默认配置的断言处失败：Notebook 绑定的是
  35/115/100，而当前 `3019ddd` 工作树对应 Python 默认值是 0/200/200。因此保存输出是旧代码
  基线的分析结果，不能描述为对当前 Provider HEAD 的干净重跑。
- 独立按 notebook 写明的 1.15 buffer 和六个 `min_size` 聚合分层复算，真实现金上界覆盖数仍为
  35→333、100→421、115→463、300→499、500→499（总数 500）；旧 balanced low-confidence
  公式覆盖数仍为 35→0、100→333、115→421、300→463、500→499。算术与保存输出一致。
- 但 artifact 只内嵌六档聚合计数，没有 500 个 condition/token、抓取响应、时间戳、排序依据
  和逐行哈希，无法从 notebook 单独重建“top-500”源集合。300/500 与 65%/35% 是手工情景方案，
  不是从官方奖励、竞争、恢复概率或风险约束优化得到的唯一最优解。

**影响与处理**

Notebook 足以支持“35 USDC 的旧低置信度路径不可用、资金太小会减少市场覆盖和恢复缓冲”这一
容量判断，也可用于说明相同净收益率下绝对收益随可部署资本近似线性变化；它不能证明 300 是
严格最低值、500 必然更赚钱，也不能替代官方 scoring/reward、库存恢复和真实净收益证据。

后续 Provider 分析应保存可重建的逐市场输入、source/config/commit hash，把默认配置作为显式
参数而非源码字符串断言，并在同一锁定环境中从头执行。完成前，本任务只把 300/500 当作待验证
的操作场景，不把它们写入自动放宽风险或 LIVE 解锁逻辑。

## 下一次验证的最低证据清单（Provider 待办）

在不修改本仓库 Agent 业务边界的前提下，Provider 后续修复至少应同时提供：

1. 已审阅的 one-UTC-day validator/profile（明确 `required_days=1` 的奖励语义，而非只改数字）；
2. 双 token 同时 reward-eligible 的秒数/名义额及订单归属证明；
3. 每次成交后的补挂、offset/hedge、未配对库存时长和费用；
4. 真实平台 `order-scoring`、reward percentage/earnings、open orders 与本地订单的交集；
5. 独立的 fills、markout、库存、交易 PnL 和奖励收入对账；
6. 运行 commit、配置 hash、session/runtime 连续性和无 taint 证明；
7. 明确保留 `live_unlock_authorized=false`，不把 SHADOW/容量分析当成 LIVE 解锁或盈利承诺。

在上述 Provider 待办完成前，本仓库只记录问题和阻塞，不修改 Provider、不部署 Provider、
不启动新的跨项目验证。

## 本轮 Agent-Poly 已修复问题记录

以下条目是审查中发现并已在当前 `agent-poly` 工作树修复的内部缺陷。它们不再作为开放问题
重复列入下一节；同时也不代表 Provider 已修改、服务已部署，或单日奖励验证已经通过。

### F-001：长公共扫描跨过 writer lease 后仍可能写入

`RuntimeService` 现在会在 tick 开始和公共扫描完成后分别续租，并且扫描结果只能通过携带
`writer_fence` 的 `publish_market_snapshot()` 发布。PostgreSQL 的 acquire、renew、heartbeat 和
事务内 writer 校验均使用 `clock_timestamp()` 判断真实数据库时钟下的租约有效期，不再使用
tick 开始时的旧 `now` 延长或认可已经过期的 lease；失去 fence 的旧 writer 在发布 mutable
projection 或不可变 snapshot 前会 fail closed。

此外，12 个串行分页请求加 120 个 book 请求（并发 8、单请求 20s）的理论最坏 wall time 约为
540s，远大于默认 30s writer lease。运行时现增加默认 20s 的整次扫描 deadline，并强制该配置
至少给 writer lease 留 5s 余量；扫描前后都续租。超时会取消剩余公共请求、保留上一份不可变
快照、记录 `PUBLIC_SCAN_TIMEOUT` 并进入 F-002 的有界退避，同时本 tick 仍执行 fail-closed
reconcile 撤掉不再安全的 BUY。这样不会为了完成长扫描持续阻塞订单安全边界，也不会因每次跨租约
退出而形成容器重启/全扫描风暴；持续超时仍表示数据源不可用，不能部署或放宽门禁。

### F-002：公共扫描失败会在每个 runtime tick 重试并形成请求风暴

运行时已把最后成功扫描、最后尝试和连续失败次数分开记录，并实现默认 30 秒、指数增长、
最高 300 秒的有界退避。退避中的 tick 不再发起新的全量扫描，但仍保留 control-plane error，
继续执行确定性 reconcile 并禁止新 BUY；成功扫描后才清零失败 cadence。这修复了单进程连续
失败时的扫描风暴，不把失败期间误记为健康。新 writer acquire 时还会从不可变 latest snapshot
恢复上次成功 cadence；若保留的 `last_error` 表示 `PUBLIC_SCAN` 失败/退避，则至少继承一次 base
backoff，避免进程重启绕过节流。

### F-003：活跃 token 缺少独立、有上限的盘口轮询

SHADOW runtime 现在按 token 缓存公共 `/book`，默认每 5 秒至多请求一次；同 tick 先对所需 token
去重，再以默认并发 4、整批 8 秒 wall-time 上限请求。同 token 的多个订单、成交判定和库存恢复
复用一次成功响应，失败的尝试也计入轮询间隔；一旦 token 到期刷新，旧 cache 会先失去本 tick
成交资格，失败/timeout 不得回退消费旧盘口。公共 I/O 前后均重新验证 writer lease，超过
`shadow_book_max_age_seconds` 的样本也不能触发成交。这个修复只覆盖活跃 token 的盘口输入和
上游请求上限；它不等价于刷新全候选的 reward/economics 元数据，也不提供官方 scoring 证据，
后一个剩余问题单独保留在 A-006。

### F-004：双腿 BUY 在同一 tick 可同时成交，且 sibling 撤单不是成交事务的一部分

任一 BUY 首次部分或全部成交后，repository 会在同一原子提交中终止该订单的未成交余量并撤销
同 condition 的全部 sibling BUY、释放对应 reservation、更新持仓/会计/generation/outbox。
runtime 同时对该 condition 建立本次调用内的成交屏障，因此即使两个 token 的盘口在同一 tick
都 crossing，也最多落一腿成交；成交后的同 tick 不会重建 BUY 对，后续只允许
position-backed maker SELL/offset 进行库存恢复。

### F-005：latest market snapshot 曾由 mutable markets projection 反推

`0010_market_snapshots.sql` 已增加 append-only `market_snapshots`，完整保存 snapshot payload、
SHA-256、生成时间和插入顺序；`get_latest_snapshot()` 直接恢复该不可变记录，mutable `markets`
仅作为当前投影。同一个 `snapshot_id` 重放相同内容保持幂等，不同内容会返回
`MARKET_SNAPSHOT_ID_CONFLICT`，发布过程也受 writer fence 保护，从而保留候选顺序、
`current_condition_ids` 和完整 lineage。

### F-006：并发初始化可能产生多个 SHADOW opening accounting boundary

memory adapter 已在同一锁和 writer-fence 校验下完成“空账本检查 + 初始化”；PostgreSQL adapter
已在同一事务内锁定并校验 runtime/lease，再检查账本并写入唯一
`shadow-opening-boundary` evidence hash。并发调用或旧 writer takeover 后不能再创建第二个开账
边界。这个修复只解决进程生命周期内的唯一 opening，不包含 UTC 日切和每日 closing，后者仍
是 A-009。

### F-007：公共响应大小检查发生在整包入内存之后

原公共 client 先用普通 `GET` 缓冲完整响应，再检查 8 MiB，异常大包仍可在检查前耗尽内存；
并发 book 请求会放大该风险。当前 sampling/book 共用流式读取：请求明确使用
`Accept-Encoding: identity`，非 identity 压缩响应在读取 body 前拒绝；响应按 64 KiB 分块累计，
非法/超限/不匹配的 `Content-Length` 和无长度流式体超过 8 MiB 都立即 fail closed，只有完整且
未超限的 body 才进入 Decimal JSON 解码。这个上限约束单个响应；总请求数和全扫描 cadence 的
剩余资源问题仍由 A-006 保留。

### F-008：memory adapter 把部分 recovery SELL 的 shadow 状态错误终止

memory adapter 曾把所有未完全成交的 shadow order 都写为 `CANCELLED`，而同一笔 managed SELL
正确写为 `PARTIAL`；PostgreSQL 路径则保持两者都是 `PARTIAL`。这会让本地 recovery SELL 的
剩余数量无法继续成交或正常撤销，造成内存模拟与 PostgreSQL 行为漂移。当前状态投影已统一为：
完整成交为 `FILLED`，部分 BUY 因奖励流动性失效为 `CANCELLED`，部分 SELL 保持 `PARTIAL`；
回归测试覆盖部分 SELL 后继续完成剩余成交并保持 UNKNOWN PnL 证据。

## Agent-Poly 本仓库仍需保留的限制

以下问题在本次 Agent-Poly 修复后仍然存在。它们不通过修改 Provider 代码来规避，也不因为
prompt、schema、成交恢复状态机或测试通过而自动消失。

### A-001：尚无正式的奖励覆盖与恢复时延遥测

本仓库当前能够确定性地保存订单、fill、持仓和会计状态，并在 SHADOW BUY 成交后撤销剩余
BUY、使用有持仓证据的 maker SELL 恢复库存；但尚未形成按 condition/token/order/time window
持久化的 `reward_eligible_quote_seconds`、双 token 同时覆盖秒数、
`reward_eligible_notional_seconds`、recovery latency 或 unpaired inventory duration。现有测试只能
证明状态转换与会计不变量，不能证明一个完整 UTC 日的奖励覆盖，更不能证明官方奖励收入。

### A-002：默认签名 policy 不是 300/500、65%/35% 的验证配置

`src/agent_poly/domain/policy.py` 仍以 `base_capital_pusd=50`、`initial_cash_pusd=200`、
`max_total_exposure_pusd=200` 为默认合同；bootstrap 也没有把“约 65% scoring quotes、35%
recovery/hedge/merge/replacement reserve”建模为可签名的显式字段。资金 notebook 的 300/500
结论是容量建议，不授权直接改写现有风险上限。正式验证前需要另行审阅并签发一致的 policy，
同时证明 reserve 没有被报价占用；否则只能报告当前小资金配置的容量限制。

### A-003：Agent→Provider publication 在部署模板中仍默认关闭

`deploy/compose.shadow.yml` 将 `AGENT_POLY_POLY_PROVIDER_PROPOSAL_ENABLED` 固定为 `false`。
因此本仓库独立 SHADOW 可以验证模型边界和本地确定性状态机，却不能证明 Agent 提案已在
Provider 上形成双 token 官方 scoring 挂单或成交后恢复闭环。在双方 response/evidence 合同
完成升级并通过审阅前，不应仅把开关设为 `true`，也不应把 Provider 的一次 `APPLIED` 响应当作
奖励流动性验证通过。

### A-004：远端服务曾耗尽服务器资源，本轮明确禁止部署

操作员在 2026-08-30 明确报告该服务已把 `ssh poly` 服务器资源用光，并要求修复完成后不要
部署。因此本轮不得 SSH 到服务器、上传源码或镜像、构建远端镜像、重启容器、启动 recorder，
也不得启动一个完整 UTC 日验证。这个禁令不因本地测试、静态检查或代码审查通过而自动解除。

未来若要重新部署，必须由操作员另行明确授权，并先独立审阅服务的 CPU、内存、磁盘、日志、
数据库连接池、容器资源限制和运行数量；在资源预算、限额和停止条件形成可验证配置前，不得把
“只启动一天”视为足够的资源保护措施。

### A-005：本地 reward-band 只能是建模资格，不能替代官方 scoring

官方 `rewards.max_spread` 的上游单位是美分/百分比点，必须无条件除以 100 后作为价格距离；
订单还必须相对由 `min_size` 合资格双侧档位计算的 reward midpoint 严格位于带内，距离等于
`max_spread` 时模型得分为 0。当前修复会保存该官方字段并对缺失证据 fail closed，但即使本地
band、数量、tick、post-only 和 Complete Set 检查全部通过，也只能标记为
`modeled_reward_band_eligible`。只有精确订单 ID 的官方 `/order-scoring=true`、认证 open orders
归属以及同窗 reward percentage/earnings 对账，才能证明平台实际计分和奖励收入。

### A-006：全候选/奖励元数据刷新周期与证据 TTL 不一致

`src/agent_poly/config.py` 当前默认 `market_scan_interval_seconds=2700`，而
`candidate_max_age_seconds` 最大只有 300。运行时按 fail-closed 合同会在 300 秒后撤掉不能继续
证明奖励资格的 BUY，但下一轮完整扫描可能还要等待约 40 分钟。这意味着默认配置不能形成一日
连续奖励流动性。当前已实现的默认 5 秒 active-token `/book` 轮询只为 SHADOW 成交判定和
position-backed recovery 提供新鲜盘口，不会刷新候选的 reward/economics/source lineage，因而
不能关闭这个缺口。简单把全扫描改成每 300 秒又会增加 `/sampling-markets`、候选订单簿、CPU、
网络和日志负载，与已报告的服务器资源耗尽风险直接相关。

在重新部署前需要设计有资源上限的“当前持仓市场轻量刷新”与“低频全候选扫描”双 cadence，
并用请求数、CPU、内存和磁盘预算证明它既不会沿用过期证据，也不会再次耗尽服务器。当前任务
不部署，因此这个问题保持开放，不能用延长 TTL 或忽略 stale 门禁来掩盖。

### A-007：SHADOW fill 仍缺 queue、成交档位与 markout 证据

`ShadowFill` 和 `shadow.fills` 当前只保存订单关联、数量、限价与成交时间；消费 book generation 时
虽保存聚合 best bid/ask 和数量，但还没有 queue-ahead、实际穿越档位、模拟模型版本及
10s/60s/300s markout。多档穿越数量的本地状态转换可以测试，但不能据此声称队列模型或成交后
价格影响已可审计。补齐 schema、采样器和 unavailable 语义前，单日验证继续阻塞。

### A-008：候选经济排序 lineage 尚不能重算

当前市场表保存 `expected_daily_pusd` 与 competition，却丢弃上游 reward_daily、实际签名 policy
base capital、`CALIBRATION_DIVISOR` 和计算模型版本。因而历史候选分数无法仅凭持久化记录完整重算，
也不能证明当时没有使用无 policy 的 50 PUSD 回退值。后续应把这些源字段、版本与证据 hash 一起
持久化；完成前它们只用于发现排序，不属于收益或单日验证证据。

### A-009：尚无 UTC 日切和可审计的 daily closing accounting boundary

当前唯一的 `shadow-opening-boundary` 只负责首次启动现金开账；后续 submit、cancel 和 fill 会追加
会计投影，但 `accounting_snapshots` 没有 `accounting_day_utc`、opening/closing 类型、前一日 closing
引用或日切状态机，`intraday_pnl_pusd` 也不会在 UTC `00:00:00` 形成经证据闭合的新日 opening。
因此跨过 UTC 午夜继续运行时，所谓“日内”PnL 实际仍是自进程账本 opening 起的累计值，无法证明
一个完整 UTC 日具有唯一开边界、唯一闭边界及连续的 cash/position/valuation lineage。

在实现 fenced、幂等的 UTC rollover 前，单日验证必须保持阻塞。后续实现至少需要：以 UTC 日期
为唯一键；在同一 writer-fenced transaction 中冻结前一日 closing 并从它派生下一日 opening；
保存前后 cash、持仓、公允价值、外部流、成交、结算和 evidence hash；缺任一输入时把该日 PnL
标为 UNKNOWN；并用午夜并发、进程重启、延迟 fill、重复 tick 和旧 writer takeover 测试证明不会
漏日切、重复日切或把跨日事件记入错误窗口。
