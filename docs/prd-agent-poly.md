# Agent-Poly 产品需求文档（PRD）

| **版本**     | v0.2-评审稿（O1–O9 已裁决）                  |
|--------------|---------------------------------------------|
| **状态**     | 评审中：O1–O9 已生效；§2 裁决矩阵仍待逐项确认 |
| **适用仓库** | agent-poly（SHADOW-only）                   |
| **取代关系** | 旧《Polymarket_Auto_Liquidity_PRD_v1.0》仅为历史参考，本文档是 Agent-Poly 唯一需求基线 |
| **关联文档** | ADR-0001 / 0002 / 0003、`runbook-shadow.md`、`migration-source.json` |

## 0. 文档说明

### 0.1 裁决约定

旧 PRD 描述的是 poly-provider（真实资金自动做市）。本文档对旧需求逐项给出四态裁决：

- **继承**：规则原样适用于 Agent-Poly。
- **删除**：在 Agent-Poly 中不存在，且 SHADOW 阶段不恢复。
- **重写**：目标保留，规则已变；以本文 §3 的规则编号（R1–R13）为准。
- **暂缓**：SHADOW 阶段不实现；进入 LIVE 适配评审时必须重新裁决。

§2 矩阵中每行的裁决仍为**建议值**（依据代码现状与 ADR 推定），操作员确认或修改后，删除"建议"字样即生效。

§6 的 O1–O9 已由操作员要求采用本次技术评估的最优方案，并自 v0.2 起成为正式实现合同。与 O1–O9 冲突的旧代码或旧文字均以 §3 与 §6 的正式规则为准；这不代表 §2 其余裁决建议已自动获批。

### 0.2 术语表（此前无定义，现锁定）

| **术语**           | **定义**                                                                                  |
|--------------------|-------------------------------------------------------------------------------------------|
| PUSD               | Paper USD。SHADOW 账本中的纸面计价单位，与真实美元无任何关联，不代表真实资金或收益。      |
| 候选快照           | `FrozenCandidateSnapshot`：一次公共扫描产生的 ≤20 个 `MarketCandidate`，带唯一 snapshot_id 与内容哈希。 |
| 轮换（Rotation）   | 把"当前持仓组合"调整为"agent 选定目标组合"的确定性过程，产物是 `RotationIntent`。         |
| RotationPolicyV1   | 离线 Ed25519 签名的轮换策略信封，是资本与限额参数的唯一真相源（见 R4 / R10）。            |
| HOLD               | 不动作终态：任务/报价在当轮放弃，不产生任何变更，可安全重试下一轮。                       |
| UNKNOWN            | 结果不可知状态：外部调用结果无法确认；账户级 UNKNOWN 触发全局冻结（见 R8）。              |
| 代际（generation） | 快照/持仓证据的版本标识；消费方与最新代际不一致即视为过期，拒绝动作。                     |
| 平台交易心跳       | Polymarket 交易 Heartbeat。SHADOW **无此能力**，本仓库任何地方都不存在该调用。            |
| 运行时活性心跳     | runtime 对 `runtime_state` 行的内部 DB 活性写入，是"最终变异屏障"；与平台交易心跳无关。   |

> 注：README 中"no submit, cancel, or heartbeat"仅指平台交易心跳；运行时活性心跳是内部机制，不违反 ADR-0002。

### 0.3 产品一句话定义

一个有界 Deep Agents worker 从冻结的公共市场快照中选出 ≤3 个目标市场；定价、资本、风险、生命周期、对账与执行全部由确定性运行时完成；执行结果是 PUSD 计价的 SHADOW 模拟成交，不触碰真实资金、真实订单或平台写接口。

## 1. 与旧产品的根本差异（重写项总述）

| **维度**   | 旧 poly-provider                        | Agent-Poly                                        |
|------------|-----------------------------------------|---------------------------------------------------|
| 决策主体   | 人工选市场 + 规则引擎报价               | 有界 agent 仅选市场（≤3 个 condition ID），其余全确定性 |
| 执行       | 真实 post-only 订单、真实资金           | SHADOW 模拟器，PUSD 纸面账本                      |
| 数据       | L2 认证端点 + WS                        | 仅未认证公共 REST 扫描                            |
| 收益       | 官方奖励/Rebate 确认与估算分层          | 无官方收益概念；仅纸面 PnL，且不作盈利声明        |
| 心跳       | 平台交易 Heartbeat 门禁                 | 无平台心跳；运行时活性心跳作内部屏障              |

## 2. 裁决矩阵（继承 / 删除 / 重写 / 暂缓）

### 2.1 数据与来源

| **旧 PRD 项**                              | **裁决建议** | **说明**                                                        |
|--------------------------------------------|--------------|-----------------------------------------------------------------|
| 奖励市场/订单簿数据                        | 重写         | 仅未认证公共端点 `/sampling-markets` + `/book`（R1）            |
| L2 认证端点（positions/orders/trades 等）  | 暂缓         | SHADOW 无账户；LIVE 评审时重评                                  |
| 平台交易 Heartbeat                         | 暂缓         | SHADOW 无此能力且设有 tripwire；LIVE 评审时重评                 |
| Market/User WebSocket                      | 暂缓         | SHADOW 用 REST 轮询扫描；实时性需求 LIVE 时重评                 |
| Gamma 市场元数据                           | 删除         | 问题标题等字段由 sampling-markets 载荷提供                      |
| Geo Gate（geoblock 硬门禁）                | 暂缓         | SHADOW 使用显式、默认拒绝的配置输入；LIVE 必须恢复真实 geoblock（O3） |
| 用户奖励份额校准（/rewards/user/*）        | 删除         | 无用户份额概念；竞争度以盘口名义值代理（R1）                    |

### 2.2 策略与报价

| **旧 PRD 项**                    | **裁决建议** | **说明**                                                          |
|----------------------------------|--------------|-------------------------------------------------------------------|
| 人工选市场创建策略               | 重写         | agent 从冻结快照选 ≤3 个；人工不直接选市场（R3）                  |
| 市场资格过滤（FR-021）           | 重写         | 轮换校验器候选门禁：非 NegRisk/Live/关闭、价格包络、经济性与证据视界（R3） |
| 机会评分（FR-022）               | 重写         | 扫描打分公式（R1），无置信度/假设展示要求                         |
| Quote Plan / 报价规则（FR-040、§10.3） | 重写   | 确定性 midpoint 报价规则（R7）                                    |
| 预期净收益模型（§10.2）          | 删除         | SHADOW 不建模 rebate/markout/库存成本；仅 R1 打分                  |
| min_size × 1.15 部分成交缓冲     | 删除         | SHADOW 无计分资格概念；LIVE 恢复真实做市时重写                    |
| 计分验证 /order-scoring（FR-041）| 暂缓         | SHADOW 无平台计分                                                 |
| 策略配置页参数（FR-030）         | 重写         | 策略无人工参数；资本与限额集中在 RotationPolicyV1（R4）           |

### 2.3 订单与执行

| **旧 PRD 项**                          | **裁决建议** | **说明**                                                      |
|----------------------------------------|--------------|---------------------------------------------------------------|
| 订单状态机（FR-042）                   | 重写         | `PENDING/LIVE/PARTIAL/FILLED/CANCEL_PENDING/CANCELLED/REJECTED/UNKNOWN`；无 SIGNED/SUBMITTING（SHADOW 无签名步骤） |
| 幂等与批量响应（FR-043）               | 重写         | intent_id + `idempotency_keys` 表；无批量提交                 |
| UNKNOWN 防重发（§10.4）                | 继承（收紧） | 撤单未确认禁止同槽位重挂、保留预留；UNKNOWN 升级为账户级冻结（R8） |
| 自动撤单（FR-045）                     | 重写         | 确定性触发：PAUSED/账户冻结/代际过期 → CANCEL（R7）           |
| post-only / tick / GTC-GTD 规则        | 暂缓         | SHADOW 模拟器无盘口穿越风险；LIVE 时重写                      |
| 接管现有订单（FR-003）                 | 暂缓         | SHADOW 无平台订单；LIVE 时重评                                |
| 余额/allowance 校验（FR-004）          | 重写         | PUSD 资本充足性检查（R6：`CAPITAL_INSUFFICIENT`）             |
| 真实签名下单 client                    | 暂缓         | LIVE 评审的前置项，且需独立授权                               |

### 2.4 风控与生命周期

| **旧 PRD 项**                     | **裁决建议** | **说明**                                                        |
|-----------------------------------|--------------|-----------------------------------------------------------------|
| 全局量化限额（FR-070）            | 重写         | PUSD 绝对值：总/单市场/事件组敞口 + 日内亏损上限（R6）          |
| 单市场风控（FR-071）              | 重写         | 单市场与事件组敞口上限（R6）；无库存时长/单边持续概念           |
| Kill Switch（FR-072）             | 继承         | 手动 engage/clear、revision CAS、确认短语；自动触发器暂缓       |
| 策略生命周期（§5.2）              | 重写         | 5 态：DRAFT/RUNNING/PAUSED/CLOSE_ONLY/STOPPED（R9）             |
| leader lease 防双活               | 重写         | Postgres writer lease + fence token                             |
| 数据新鲜度门禁（§12.1）           | 重写         | 代际模型 + market_data_fresh / economics_fresh 输入位（R2/R6）  |

### 2.5 收益与对账

| **旧 PRD 项**                     | **裁决建议** | **说明**                                                        |
|-----------------------------------|--------------|-----------------------------------------------------------------|
| 平台确认/暂估收益分层（§4.1）     | 删除         | SHADOW 无官方奖励入账；`/earnings` 恒 `profitability_claim: false` |
| NAV 真相公式与日末对账（§4.2、FR-061） | 重写（简化）| PUSD 账本：权益 = 可用 + 预留 + 持仓公允；由 runtime 单写者维护（O8） |
| 奖励确认任务 / Maker Rebate       | 删除         | SHADOW 无此数据源                                               |
| CSV 导出（FR-062）                | 暂缓         | 非阻断                                                          |
| 收益页面双视图（§7.5）            | 删除         | 由 accounting 页"无盈利声明"口径取代                            |

### 2.6 前端

| **旧 PRD 项**                     | **裁决建议** | **说明**                                                        |
|-----------------------------------|--------------|-----------------------------------------------------------------|
| 旧 8 页信息架构（§6.1）           | 重写         | 新 8 页：control-center / agent / markets / portfolio / orders / risk / accounting / audit |
| 策略启动/配置等交易控制           | 删除         | 前端仅保留：queue agent run、kill switch、lifecycle pause/close_only（经 BFF + Idempotency-Key） |
| 数据状态标签与诚实空态（§4.4、§6.3） | 继承       | 无数据读接口必须返回 unavailable，前端展示诚实不可用态，禁止伪造 |
| 移动端只读 + 紧急停止             | 暂缓         | SHADOW 仅桌面                                                   |

### 2.7 运维、安全与合规

| **旧 PRD 项**                     | **裁决建议** | **说明**                                                        |
|-----------------------------------|--------------|-----------------------------------------------------------------|
| 密钥不出后端 / 前端不见私钥       | 继承（收紧） | 无任何交易私钥；Ed25519 签名私钥永不上传、仅存在于受信本地机    |
| 审计日志（FR-090）                | 继承         | append-only `audit_log`                                         |
| 单操作员假设                      | 继承         | 控制面 = loopback + SSH 隧道 + control token；无多用户/权限分级 |
| 部署拓扑                          | 重写         | SHADOW-only 独立 Compose 项目（ADR-0002 + runbook）             |
| 监控告警（第三方通知）            | 重写         | 结构化日志 + UI 强提醒；第三方通知暂缓                          |
| Geo 合规声明                      | 暂缓         | SHADOW 不交易；LIVE 评审时恢复为 P0 硬门禁                      |
| 旧代码资产的继承范围              | 删除         | 未从 poly-provider 拷贝任何运行时代码；`migration-source.json` 仅作基线参照与审计依据 |

## 3. 行为规则（重写项正式规格）

> 标注"现状固化"= 规则与当前代码一致，本文档予以追认；标注"正式裁决，待编码"= 规则已获操作员批准，但当前实现仍需迁移。两者都是验收合同，不能因代码尚未实现而降级为可选项。

### R1 候选扫描与打分（现状固化）

- 数据源：仅 `GET /sampling-markets`（最多 12 页，游标去重）与 `GET /book`；base URL 固定 `https://clob.polymarket.com`（测试可显式放开）。
- 预过滤：恰好 2 个互异 token、`rewards_daily_rate` 合计 > 0、`end_date_iso` 可解析且带时区；任一不满足即丢弃。
- 短名单：仍满足资格门禁的当前非 STOPPED 市场作为 evidence pin 优先刷新，再按 `reward_daily` 降序（condition_id 字典序打破平局）补足前 60；拉取双侧订单簿（并发 ≤8，每侧最多 100 档）。pin 仅保证当前市场取得同轮新证据，不构成排名加分。
- `competition` = 双侧盘口 Σ(price×size)；为 0 或拉取失败则该候选丢弃。
- `expected_daily_pusd = reward_daily × min(1, base_capital_pusd / competition) / CALIBRATION_DIVISOR`；`base_capital_pusd` 必须来自当前有效的签名 `RotationPolicyV1`，不得使用模块级常量。
- `CALIBRATION_DIVISOR = 2` 在 v0.2 中仅定义为候选排序使用的保守启发式折扣，不是奖励、收益或盈利预测。扫描记录必须保存 reward_daily、competition、base capital、divisor 与计算模型版本；未来只有取得真实奖励与盘口占用证据后才可重新校准。
- 快照总数 ≤20：先纳入同轮成功刷新且仍满足门禁的当前非 STOPPED 市场，再按 `expected_daily_pusd` 排名补足其余席位；snapshot_id 含 UTC 时间戳与随机后缀，内容可哈希。无法刷新、证据陈旧或已不合格的当前市场不得作为可继续加仓候选。
- 节奏：`MARKET_SCAN_INTERVAL_SECONDS ≥ 300`（默认 2700s）；空扫描/扫描失败 fail-closed，保留上一份快照。

### R2 快照与代际模型（现状固化）

- proposal 必须绑定产生它那份快照的哈希；哈希不匹配 → `SNAPSHOT_HASH_MISMATCH`。
- 快照年龄 > `CANDIDATE_MAX_AGE_SECONDS`（≤300s）→ `SNAPSHOT_STALE`，校验失败。
- 报价/订单意图携带代际；与当前代际不一致 → `SNAPSHOT_GENERATION_STALE`。
- proposal 超过 `PROPOSAL_TTL_SECONDS`（≤600s）未被编译 → intent 记 `EXPIRED`。

### R3 Agent 选择契约（现状固化）

- 输出 schema 仅五字段：`mode`（`NORMAL`/`CAUTIOUS`/`HOLD`）、`target_condition_ids`（≤3 且互异）、与 target 顺序严格一致且精确合计为 1 的 `relative_weights`、`portfolio_rationale`（≤4000 字符）、`confidence`（0–1）。无价格、绝对数量、订单、资金或风险上限字段。
- `rationale_by_condition` 与 `risk_notes` 不属于模型 schema；候选拒绝原因、风险说明和校验理由由确定性 compiler 产生并持久化，不接受模型自报风险作为证据。数据库保留旧列仅用于兼容历史行，新提案固定写入 `{}` / `[]`。
- `HOLD` 不得携带 target 或 weight；`NORMAL`/`CAUTIOUS` 必须携带 ≥1 个 target 及等长、正数、有穷、≤1 的有序权重。
- 内部轮换动作不由模型或 CLI 单独提供：`HOLD` 派生 `HOLD`，`NORMAL`/`CAUTIOUS` 派生 `REBALANCE`。显式 Provider publisher 只接受 `proposal_id`，并且只能从已 `ACCEPTED` 的持久化提案生成请求。
- 当前 SHADOW `ProposalCompiler` 只消费派生后的 `HOLD`/`REBALANCE` 选择动作，资金仍由签名 `RotationPolicyV1` 决定；`mode` 与 `relative_weights` 仅由显式 Provider publication 路径消费。P6 Agent-SHADOW 对比因此不是 Provider 权重链路已完成的证明。
- 候选门禁（轮换校验器）：非 closed 且 accepting_orders、非 NegRisk、非 Live 体育、midpoint ∈ [0.10, 0.90]、`expected_daily_pusd > 0` 且 `competition > 0`、`minimum_capital_pusd ≤ base_capital_pusd`、结束时间晚于"次日 UTC 00:00 + 36 小时"（证据视界）。
- 调整幅度：新增 + 移除数量 ≤ `max_adjustments_per_job`；目标数 ≤ `max_active_markets`。
- 改进门槛（同时有增有删时逐对比较）：新候选 `expected_daily_pusd` 相对被移除者绝对提升 ≥ 2 PUSD 且相对提升 ≥ 25%。
- 再入场冷却：某 condition 停止后 `reentry_cooldown_hours`（≥24h）内不得重新加入。
- 敞口投影：`base_capital_pusd × 目标数 + 被移除但仍有仓/挂买的已分配资本 ≤ max_agent_exposure_pusd`。
- 预算（每任务）：≤2 次实际模型调用、≤8 次图递归、总时长 ≤90s、输出 ≤1200 token、输入 ≤32 KiB；无 SDK 内部重试、无模型 fallback。
- 失败分类：429 → 按 `Retry-After` 冷却（截断 1s–24h，默认 30min）；超时/连接错误/5xx → 冷却 30min；调用/递归超限 → 直接 HOLD 不冷却；其余 → `AGENT_RUN_REJECTED`。冷却按 (provider, model) 维度生效。
- 节奏：任务间隔 ≥ `min_interval_minutes`（≥45min），每 24h ≤ 12 个任务；预算耗尽时调度端不排队，手动端点返回 429。

### R4 RotationPolicyV1 字段与生命周期（现状固化 + 正式裁决，待编码）

字段（全部参与 Ed25519 签名，canonical JSON）：

| **字段**                          | **默认** | **约束**     |
|-----------------------------------|----------|--------------|
| schema_version                    | rotation-policy-v1 | 固定   |
| policy_id                         | —        | 唯一标识     |
| build_sha / decision_policy_hash / risk_policy_hash / model_contract_hash | — | 四重绑定，任一不匹配即拒绝 |
| valid_from / valid_until          | —        | UTC；bootstrap 签发 24h |
| base_capital_pusd                 | 50       | Decimal      |
| max_agent_exposure_pusd           | 200      | Decimal      |
| initial_cash_pusd                 | 200      | Decimal；PUSD 初始纸面现金 |
| max_intraday_loss_pusd            | 20       | Decimal；UTC 日内最大亏损 |
| max_total_exposure_pusd           | 200      | Decimal      |
| max_market_exposure_pusd          | 50       | Decimal      |
| max_event_group_exposure_pusd     | 100      | Decimal      |
| max_active_markets                | 3        | 1–3          |
| min_interval_minutes              | 45       | ≥45          |
| max_adjustments_per_job           | 3        | 1–3          |
| min_midpoint / max_midpoint       | 0.10 / 0.90 | Decimal   |
| min_absolute_improvement_pusd     | 2        | Decimal      |
| min_relative_improvement          | 0.25     | Decimal      |
| reentry_cooldown_hours            | 24       | ≥24          |

资本与限额关系必须满足：

```text
base_capital_pusd <= max_market_exposure_pusd
max_market_exposure_pusd <= max_event_group_exposure_pusd
max_event_group_exposure_pusd <= max_total_exposure_pusd
max_agent_exposure_pusd <= max_total_exposure_pusd
```

日内损益窗口固定为 UTC `00:00:00–24:00:00`。缺少完整开闭边界、外部流、成交、持仓估值或结算证据时，PnL 必须保持 UNKNOWN，不得以 0 代替。

生命周期规则：

- 验证时机：runtime 安装 policy 文件时验证一次；每次编译 proposal 时重新验证。
- 过期/未生效：新 BUY 准入拒绝（`POLICY_EXPIRED_OR_NOT_YET_VALID` / `ROTATION_POLICY_DENIED`）；退出与 CLOSE_ONLY 卖出不受限（ADR-0001）。
- 续签采用原子热更新，不依赖 runtime 重启：操作员在受信本地机生成并验证新 policy；新旧 policy 有效期至少重叠 1h；仅上传签名 JSON 到临时路径，再以原子 rename 切换，私钥永不上传。
- Runtime 按文件内容 hash 检测变更，重新验证签名、四重绑定、policy_id、有效期与单调更新条件。验证成功后事务安装；失败时保留上一份有效 policy 并记录 risk event。
- 到期前 6h、1h、15min 产生 risk event 与 UI 强提醒。到期后拒绝新 BUY，但 cancel、已有仓位的 CLOSE_ONLY SELL 与确定性对账必须继续可用。
- 上述签发、验证、上传、原子切换、API 验证与回退步骤必须写入 `runbook-shadow.md`。

### R5 失败 → 状态映射表（现状固化）

| **失败**                                             | **落点**                                      | **恢复**                     |
|------------------------------------------------------|-----------------------------------------------|------------------------------|
| 签名/四重绑定不匹配、快照哈希/年龄、候选门禁、限额   | proposal 校验失败，不产生 intent              | 下一轮任务自然重试           |
| provider 429/超时/连接/5xx、解析错误                 | job 以 HOLD 持久化完成 + provider 冷却        | 冷却结束后自动恢复           |
| 模型调用/递归超限、预算耗尽                          | job HOLD（无冷却）/ 不排队                    | 下一调度窗口                 |
| proposal 超 TTL 未编译                               | intent `EXPIRED`                              | 不可恢复，需新 proposal      |
| 执行端口异常、响应缺 platform_order_id               | 订单 `UNKNOWN`，保留亏损预留                  | 见 R8                        |
| 撤单未确认                                           | 订单 `UNKNOWN`，预留保留，同槽位禁止重挂      | 见 R8                        |
| 平台明确拒单                                         | 订单 `REJECTED`，释放预留                     | 可重新报价                   |

### R6 最终边界门禁清单（现状固化）

所有订单意图（BUY 与 SELL 共同）：

1. `ACCOUNT_STATE_UNKNOWN`：账户状态非 HEALTHY 即拒。
2. `KILL_SWITCH_ENGAGED`：Kill Switch 启用即拒。
3. `CORE_UNHEALTHY`：核心组件不健康即拒。
4. `GEO_DENIED_OR_UNKNOWN`：geo 输入位非允许即拒。SHADOW 使用 `AGENT_POLY_SHADOW_GEO_ALLOWED` 显式注入，默认 `false`；runtime 未显式配置为 `true` 时不得生成 BUY。该字段不得复用于未来 LIVE，LIVE 必须重新接入真实 geoblock。
5. `SNAPSHOT_GENERATION_STALE`：代际不一致即拒。

BUY 追加：6. `STRATEGY_NOT_RUNNING`；7. `HEARTBEAT_NOT_ARMED`（运行时活性心跳未就绪）；8. `MARKET_DATA_STALE`；9. `ECONOMICS_STALE`；10. `INTRADAY_PNL_UNKNOWN`（未知即拒，fail-closed）；11. `INTRADAY_LOSS_LIMIT`；12. `ROTATION_POLICY_DENIED`；13. `CAPITAL_INSUFFICIENT`（可用资本 < intent 最大亏损）；14. `TOTAL_EXPOSURE_LIMIT`；15. `MARKET_EXPOSURE_LIMIT`；16. `EVENT_GROUP_EXPOSURE_LIMIT`。

SELL 追加：6. `STRATEGY_CANNOT_SELL`（仅 RUNNING/CLOSE_ONLY 可卖）；7. `POSITION_EVIDENCE_REQUIRED`；8. `POSITION_EVIDENCE_MISMATCH`；9. `POSITION_GENERATION_STALE`；10. `SELL_EXCEEDS_POSITION`。

### R7 SHADOW 报价与成交规则（现状固化 + 方案1优化生效）

报价决策（`QuoteDecisionEngine`，模型不参与，采用方案1：动态价差 + 库存控制 + Complete Set 锁利）：

- 代际过期 → HOLD；PAUSED → CANCEL；账户冻结（Kill Switch 或 UNKNOWN）→ CANCEL。
- `MarketCandidate` 必须按 `token_ids` 相同顺序保存两个 `token_midpoints`，不得再用单一 midpoint 代表整个二元市场。
- 动态价差（Spread）与库存倾斜（Inventory Skew）定价：
  - 基础半价差 `default_half_spread`（默认 0.01）；最小变动单位 `tick_size`（0.01）；风控留存 `complete_set_margin`（0.02）。
  - 持仓偏置 `skew`：按已有持仓数量 q 阶梯计算 `skew = floor(min(max_skew, q * gamma) / tick_size) * tick_size`。
  - BUY 挂单价：`P_buy = max(0.01, min(0.99, Mid - half_spread - skew))`。
  - CLOSE_ONLY SELL 挂单价：`P_sell = max(0.01, min(0.99, Mid + half_spread - skew))`（多头积压时主动降低卖价以促成平仓）。
  - 配对完整集（Complete Set）预算硬约束：对二元市场两端 BUY 挂单价强制要求 `P_Yes + P_No <= 1.00 - complete_set_margin`，单笔双边买入成本上限锁定在 0.98 以内。
- RUNNING 对两个 outcome token 分别维护一个 BUY slot；每个 slot 的预算与数量为：

  ```text
  slot_budget_pusd = base_capital_pusd / 2
  target_quantity[token] = floor(slot_budget_pusd / token_midpoint[token])
  max_loss_pusd[token] = target_quantity[token] * price[token]
  ```

- 两个 BUY slot 的最大亏损合计不得超过该策略的 `base_capital_pusd`。数量 < 1 或低于公开市场 `min_size` 时该 slot HOLD，不得为凑单扩大预算。
- CLOSE_ONLY 不再产生 BUY：无仓 → CANCEL；有仓 → 仅对有持仓证据的 token 产生 SELL，价格使用带价差与持仓倾斜的确定性 sell_price，数量 = 该 token 的完整证据持仓量。
- RUNNING 且输入新鲜：slot 无开放单 → PLACE，有开放单且参数变化 → AMEND（Cancel-First 模式）；价格与数量均由上述确定性规则产生。
- 撤单未确认 → 同槽位禁止 PLACE/AMEND（`CANCEL_UNCONFIRMED` → HOLD）。
- 只有 `CANCELLED/REJECTED/FILLED` 终态允许替换。

SHADOW 成交（`ShadowExecutionPort`）：

- 本地 `ShadowExecutionPort.submit/cancel` 是允许的纸面账本操作：submit 恒接受并置 LIVE；cancel 在订单存在且非 FILLED 时确认。它们不是平台写调用。
- Runtime 对活跃 token 独立执行公共 `GET /book` 轮询，默认 `book_poll_interval_seconds = 5`；book 样本年龄 > `shadow_book_max_age_seconds = 10` 时不得触发成交。
- BUY 使用最新 best ask，SELL 使用最新 best bid；只有订单 `created_at` 之后的新 book generation 才能触发成交，同一 generation 的同一档流动性只能消费一次，禁止重复成交。
- 穿越判定：BUY observed ask <= 限价；SELL observed bid >= 限价。`available_quantity` 为所有穿越限价档位的可用数量之和；成交按**订单限价**记账，数量 = min(剩余, available_quantity)，支持 LIVE→PARTIAL→FILLED。
- 每次成交保存 book generation、book observed_at、best bid/ask、queue-ahead、成交档位和模拟模型版本；10s/60s/300s markout 缺失时标记 unavailable，不得填 0。
- 模拟器无认证客户端。Tripwire 只禁止 `platform_submit`、`platform_cancel`、`platform_heartbeat`、`place_order` 等平台能力；不得禁止本地 `ShadowExecutionPort.submit/cancel`，避免与 SHADOW 自身接口冲突。

### R8 UNKNOWN 语义与冻结范围（现状固化 + 正式裁决，待编码）

- 订单 UNKNOWN（提交/撤单结果不可知）→ 账户状态置 UNKNOWN → **账户级冻结**：所有新意图被 R6 门禁拒绝，报价引擎对全部市场输出 CANCEL。
- 与旧 PRD 的差异：旧系统按市场冻结；Agent-Poly 有意收紧为账户级（SHADOW 下 UNKNOWN 本应恒不可达，出现即视为缺陷）。
- 恢复端点固定为 `POST /api/v2/risk/unknown/reconcile`，必须携带 Idempotency-Key、actor、reason、revision CAS 与确认短语 `RECONCILE AND CLEAR SHADOW UNKNOWN`。
- 恢复前必须：Kill Switch 已 engage；runtime writer heartbeat 新鲜；所有 UNKNOWN 订单均已根据 shadow order/fill/事务证据确定性归并为终态；预留、持仓、会计与 generation 一致；UNKNOWN 数量为 0；PnL authoritative。
- 端点只允许触发“重新核对并在证据完整时清除”，不得接受 `force=true`，不得让操作员直接覆盖订单状态。任一证据缺失时继续冻结并写 audit/risk event。

### R9 策略生命周期（现状固化）

- 5 态：`DRAFT → RUNNING → {PAUSED, CLOSE_ONLY} → STOPPED`。
- `DRAFT → RUNNING`：仅由已应用轮换 intent 产生；无人工"启动策略"端点。
- `RUNNING → PAUSED / CLOSE_ONLY`：控制 API（revision CAS + Idempotency-Key）。
- 轮换移除某市场：有持仓或挂买 → 进入 CLOSE_ONLY-until-flat；平仓且撤单完成后 → STOPPED（记录 `stopped_at`，供 R3 再入场冷却）。
- Kill Switch 不是生命周期状态，是账户级横切门禁。
- 旧 PRD 的 PRECHECK / STOPPING / ERROR 三态确认删除（预检由 R6 门禁内联，停止无两阶段，错误态由账户级 UNKNOWN 承载）。

### R10 配置真相源仲裁（正式裁决，待编码）

- RotationPolicyV1 是资本与限额参数的唯一真相源。以下冲突按此裁决修复：
  1. 删除 `persistence/postgres.py` / `persistence/memory.py` 中硬编码的活跃市场上限（`active >= 3`），改读已安装 policy 的 `max_active_markets`。
  2. `GET /settings/public` 改为返回已安装 policy 的实际值，不再硬编码 50/200/3。
  3. 扫描器的 `BASE_CAPITAL_PUSD` 应来自 policy 的 `base_capital_pusd`，不再用模块级常量。
  4. R4 新增的初始现金、日内亏损、总/单市场/事件组敞口均从签名 policy 注入 `AccountRiskState`，不得由环境变量或代码默认值覆盖。
- `CALIBRATION_DIVISOR = 2` 保留为有版本的排序启发式参数；不得以当前 SHADOW PnL 声称完成校准，因为 SHADOW 没有官方奖励归因。未来修改必须同时提交真实奖励/盘口占用证据、回放结果和新模型版本。

### R11 心跳术语（现状固化）

- 本仓库"心跳"默认指运行时活性心跳（内部 DB 写入，最终变异屏障）；平台交易心跳在 SHADOW 不存在，文档与代码注释中出现时必须带"平台"限定词。
- `HEARTBEAT_NOT_ARMED` 门禁中的 `heartbeat_armed` 指运行时活性心跳就绪。

### R12 执行与会计写入责任（正式裁决，待编码）

下列六张表全部由持有有效 writer fence 的 runtime 单写者维护：

| **表** | **唯一写入方** | **职责** |
|--------|----------------|----------|
| `orders` | Runtime / OrderManager | 订单状态机、platform/shadow ID、UNKNOWN 与终态 |
| `positions` | Runtime / shadow fill projector | 按 token 聚合的持仓证据与 generation |
| `loss_budget_reservations` | Runtime / LossBudgetPort | BUY 最大亏损的 RESERVED/RELEASED/CONSUMED |
| `accounting_snapshots` | Runtime / accounting projector | PUSD 现金、权益、敞口、日内 PnL 与证据 hash |
| `risk_events` | Runtime / risk reconciler | 风险门禁、证据缺失、policy 到期与 UNKNOWN 事件 |
| `outbox` | Runtime / domain transaction | 与领域变更同事务产生的后续事件 |

- Shadow fill、managed order、position、loss reservation、accounting、risk event 与 outbox 的相关变更必须在同一 PostgreSQL 事务内检查 writer fence 后提交；不得依靠异步最终一致性修补资金状态。
- API 对上述表只读。控制 API 只允许写 Kill Switch、lifecycle、显式控制请求与 append-only audit，不得直接改订单、持仓、预留或会计。
- 在对应写入方接线并通过 PostgreSQL 集成验收前，orders/positions/accounting/risk-events 等读接口必须返回 `available=false` 与原因，不得用空数组或 0 伪装当前证据。

### R13 当前迁移里程碑与 Agent 基线（正式裁决，待编码）

- `QuoteDecisionEngine`、`OrderManager`、`ShadowExecutionPort`、queue-aware book feed、position/reservation/accounting projector 与 UNKNOWN 恢复全部属于当前 SHADOW 迁移里程碑；未接入 `RuntimeService.tick()` 前不得宣布 SHADOW MVP 完成。
- 实施顺序：Policy 单一真相源 → PostgreSQL 执行端口 → 双 token quote/slot reconciliation → OrderManager → 新鲜 book/queue-aware fill → position/accounting → UNKNOWN 恢复 → 前端诚实状态 → Compose/远端隔离验收。
- 每个 Agent 选择必须与相同快照、相同 quote policy、相同风险参数下的纯规则 Top-N baseline 对照。Agent 只有在成本后 PnL、最大回撤或资本效率获得稳定、可归因改善时才保留；模型 confidence、扫描排名与 expected reward 均不能作为 uplift 证明。
- Agent 只在已经通过确定性净 edge、流动性、事件风险与数据质量门禁的候选中做组合选择，不得替代经济性模型。

## 4. 成功指标（SHADOW，正式裁决）

| **指标**               | **目标**                                  |
|------------------------|-------------------------------------------|
| 扫描产出率             | 每轮产出 ≤20 候选快照，或 fail-closed 保留旧快照并留痕 |
| agent 失败归宿         | 100% 落 durable HOLD，无重试风暴，冷却记录正确 |
| 轮换安全               | 签名/绑定/时效任一不满足时，零 intent 被应用 |
| 执行原子性             | order/fill/position/reservation/accounting/outbox 同事务且 writer fence 有效 |
| SHADOW 隔离            | tripwire 测试通过；无任何平台写调用        |
| 订单 UNKNOWN           | 恒为 0；出现即缺陷，未完成证据对账不得解除 |
| 读接口诚实性           | 无写入方或证据不完整时返回 unavailable，前端无伪造数据 |
| 成交真实性             | 仅新鲜 book generation 可成交；queue-ahead、可用量和 markout 可审计 |
| 会计完整性             | 每个完整 UTC 日具备开闭边界、成交、持仓、公允价值、外部流、结算与 evidence hash |
| Agent 增益             | 与同快照纯规则 baseline 对照；报告成本后 PnL、最大回撤、资本效率和模型成本，不以 confidence 代替结果 |
| 盈利声明               | 仅在有效成交额、完整账本与连续完整 UTC 窗口成立后给出有限历史结论；永不保证未来盈利 |

## 5. SHADOW 验收标准（正式裁决）

| **ID**     | **场景**       | **Given / When / Then** |
|------------|----------------|--------------------------|
| AC-SH-001  | 扫描产出       | Given 公共端点可用，When 扫描轮触发，Then 同轮刷新仍合格的当前市场并按排名补足总计 ≤20 个候选，且 snapshot_id 唯一；端点失败时保留旧快照并记录事件；已有 active/CLOSE_ONLY 策略引用不得因整体替换破坏 |
| AC-SH-002  | agent 生命周期 | Given 已排队任务，When worker 认领执行，Then proposal 持久化；429/超时时 job 为 HOLD 且产生冷却记录 |
| AC-SH-003  | 签名绑定       | Given 篡改任一 policy 字段，When 验证，Then 拒绝且不产生 intent |
| AC-SH-004  | 轮换应用       | Given 合法 proposal，When runtime 编译应用，Then strategies 按 additions/removals 变更；policy 过期时拒绝新 BUY 且退出仍可用 |
| AC-SH-005  | CLOSE_ONLY 平仓 | Given 被移除市场仍有持仓，When 轮换应用，Then 进入 CLOSE_ONLY；平仓完成后进入 STOPPED 并记录 stopped_at |
| AC-SH-006  | 模拟成交       | Given LIVE shadow 订单和订单创建后的 ≤10s book generation，When best ask/bid 穿越限价，Then 在 queue/available quantity 上限内按限价成交，同一 generation 不重复消费，部分成交状态迁移正确 |
| AC-SH-007  | 撤单未确认     | Given 撤单结果未确认，When 同槽位重挂，Then 被拒绝且预留保留 |
| AC-SH-008  | Kill Switch    | Given engage，Then 所有新 BUY 拒绝；clear 需 revision CAS + 确认短语，门禁未满足时 clear 拒绝 |
| AC-SH-009  | 无人工下单     | OpenAPI 表面断言不存在任何人工下单端点 |
| AC-SH-010  | LIVE tripwire  | SHADOW 组成中调用 `platform_submit/platform_cancel/platform_heartbeat/place_order` 等平台能力触发 AssertionError；本地 shadow submit/cancel 正常可用 |
| AC-SH-011  | 前端           | 8 页全部渲染或诚实不可用态；变更操作经 BFF 且带 Idempotency-Key |
| AC-SH-012  | 部署隔离       | 按 runbook 执行，生产容器 ID/重启计数/健康/资源在部署前后零变化 |
| AC-SH-013  | 读接口诚实性   | 无写入方的读接口（orders/positions/accounting 等）返回 unavailable 而非空表伪装 |
| AC-SH-014  | 配置泄露       | `/settings/public` 不含任何秘密材料，并返回已安装 policy 的实际非秘密参数 |
| AC-SH-015  | Policy 热更新  | Given 新旧 policy 至少重叠 1h，When 原子替换签名 JSON，Then runtime 验证并安装；无效文件保留旧 policy 且告警 |
| AC-SH-016  | 原子会计       | Given submit/cancel/fill，When runtime 提交状态，Then managed order、预留、持仓、会计与 outbox 同事务提交；fence 丢失时零变更 |
| AC-SH-017  | UNKNOWN 恢复   | Given 账户 UNKNOWN，When 调用 reconcile 端点，Then 仅在 shadow 账本、预留、持仓、会计与 generation 全部一致且 UNKNOWN=0 时 CAS 清除；不存在强制覆盖路径 |
| AC-SH-018  | Agent baseline | Given 同一候选快照，When 分别运行 Agent 与规则 Top-N，Then 两者使用相同 quote/risk/fill 模型并分别记录成本后 PnL、回撤、资本效率和模型成本 |
| AC-SH-019  | 盈利证据窗口   | Given 至少两个相邻完整 UTC 日，Then 必须具有有效成交额、成本后 PnL、完整会计边界、零历史 gate denial、零 UNKNOWN 与零证据 taint 才可用于有限历史盈利结论 |

## 6. O1–O9 正式裁决记录（已生效）

| **ID** | **问题** | **正式裁决** | **落点** |
|--------|----------|--------------|----------|
| O1 | 方案1做市定价与配对锁利 | 双 token 各分配 `base_capital_pusd / 2`；`floor(slot_budget / midpoint)`；采用动态 Spread、持仓偏置 Skew，以及 $P_{Yes}+P_{No} \le 0.98$ Complete Set 预算硬约束 | R7 |
| O2 | observed_price 来源与新鲜度 | Runtime 公共 `/book` 默认 5s 轮询、10s 过期；BUY=best ask、SELL=best bid；仅订单后的新 generation 可成交且单次消费 | R7 |
| O3 | SHADOW `geo_allowed` | `AGENT_POLY_SHADOW_GEO_ALLOWED` 默认 false，runtime 必须显式 true；未来 LIVE 禁止复用，须接真实 geoblock | R6 |
| O4 | UNKNOWN 恢复 | 新增证据驱动的 `/api/v2/risk/unknown/reconcile`；Kill Switch、CAS、确认短语和完整对账缺一不可；禁止 force/人工覆盖 | R8 |
| O5 | Policy 续签 | 本地签名验证、至少 1h 重叠、临时上传 + 原子 rename、runtime hash 热加载；6h/1h/15min 告警；失败保留旧 policy | R4 |
| O6 | divisor 与 base capital | base capital 来自签名 policy；divisor=2 仅为版本化排序折扣，不是收益模型，不能用无官方奖励的 SHADOW PnL 宣称校准 | R1 / R10 |
| O7 | PUSD 限额 | Policy 新增 initial cash=200、日损=20、总敞口=200、单市场=50、事件组=100；全部参与签名与关系校验 | R4 / R6 / R10 |
| O8 | 六张表写入方 | orders/positions/reservations/accounting/risk-events/outbox 全部归 runtime 单写者；相关资金状态同事务、同 fence | R12 |
| O9 | 执行接线里程碑 | 属于当前 SHADOW 迁移里程碑，不是后续可选项；完成 runtime 全链路、PostgreSQL、前端与隔离验收后才能称 MVP 完成 | R13 |

## 7. 当前系统评估与优化优先级

### 7.1 已锁定判断

- Agent-Poly 的风险架构优于旧系统，但当前仍以设计与组件测试证据为主，尚未证明 PostgreSQL、Compose 或长期运行中的风控有效性。
- Agent-Poly 当前没有可比较的成交、有效成交额、资本利用率或成本后 PnL，不得宣称比旧系统更赚钱。
- 公共 reward/competition 启发式只适合候选发现，不能替代官方奖励份额、order scoring、rebate、queue position、markout、费用、库存和结算证据。
- 迁移继续保持 SHADOW-only。旧系统的经济性与 queue-aware 能力只能通过隔离的离线数据集或只读研究流水线提供评估证据，不得把旧账户凭据、L2 client、数据库或运行时代码挂入 Agent-Poly；任何真实平台写能力仍属于未来独立 LIVE 评审。

### 7.2 实施优先级

| **优先级** | **优化项** | **完成门槛** |
|------------|------------|--------------|
| P0 | 执行与会计原子闭环 | R12 六张表同事务、writer fence、PostgreSQL 集成测试全部通过 |
| P0 | Queue-aware 新鲜盘口模拟 | R7 的 5s/10s/generation/queue/markout 合同全部可审计 |
| P0 | Agent 与规则 baseline 对照 | 同快照、同 quote/risk/fill；分别产出成本后 PnL、最大回撤、资本效率和模型成本 |
| P1 | 权威经济性研究输入 | 通过隔离离线数据集/只读研究流水线提供奖励、scoring、rebate、成本与 markout；带时间戳/来源 hash，估算不进入确认收益，Agent-Poly 不挂载旧凭据或数据库 |
| P1 | 定价与库存控制 | 确定性 quote policy 纳入 spread、波动、事件时距、库存和 adverse selection，并通过回放/SHADOW |
| P1 | Policy 真相源与过期退出 | 移除全部资本/限额硬编码；policy 过期时 cancel/CLOSE_ONLY SELL 仍可执行 |
| P1 | UNKNOWN 证据恢复 | AC-SH-017 通过且不存在强制清除路径 |
| P2 | 完整 SHADOW 资格窗口 | AC-SH-019 通过；零 taint、零 UNKNOWN、零历史 gate denial |

### 7.3 明确禁止的结论

- `LIVE`、`RUNNING`、`PLACE`、模型 confidence、扫描排名、expected reward、零成交 PnL 或当前 gate allowed 均不能证明正在赚钱或已有活跃报价。
- 缺失、PARTIAL、UNKNOWN 或 unavailable 证据不得按 0 填充，也不得被完整性 hash 单独覆盖。
- SHADOW 历史盈利（即使有效）只能支持有限的过去窗口结论，不能保证未来盈利，更不能自动授权 LIVE。
