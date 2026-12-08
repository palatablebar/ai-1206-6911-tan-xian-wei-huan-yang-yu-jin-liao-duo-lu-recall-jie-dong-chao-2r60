# 发料单裁决（issue_order_dispatch）规格契约

## 1. 定位与入口
从现有预浸料检索入口（`prepreg_req_parser` 归一化、`autoclave_lot_recall` 召回、
`thaw_expiry_gate` 门控）出发，为多个铺层工位一次生成发料单，逐工位列出配卷、容差替代
与缺额，并对跨工位争用与「唯一可用卷」分流给出审计。

- 门面：`PrepregPipeline.generate_issue_order(payload, as_of_utc=...)`
- HTTP：`POST /api/issue-order/generate`
- CLI：`python -m resin_prepreg_recall.cli issue-order --input <payload.json>`
- 纯标准库实现，不交叉导入兄弟模块私有实现；仅通过 `pipeline.py` 协同。

## 2. 硬拦截层（不可分配，任何排序都无法翻盘）
候选卷先过门控，再过裁决层硬兼容；任一不满足即进入该工位 `blocked_candidates`，
并区分 `blocked_layer`：

| 层 | 原因码 | 含义 |
|---|---|---|
| `THAW_GATE` | `BLOCKED_THAW_EXPIRED` / `BLOCKED_FREEZER_TEMP_EXCURSION` / `BLOCKED_COLD_CHAIN_BROKEN` 等 | 解冻半开窗或冷链规则拦截 |
| `DISPATCH_ELIGIBILITY` | `BLOCKED_STATION_INCOMPATIBLE` | 工位不在卷的 `compatible_stations` 内 |
| `DISPATCH_ELIGIBILITY` | `BLOCKED_CURE_PROCESS_INCOMPATIBLE` | 工艺标签不匹配，或固化温度差超出容差 |
| `DISPATCH_ELIGIBILITY` | `BLOCKED_RESIN_OUT_OF_TOLERANCE` | 树脂含量差超出容差 |
| `DISPATCH_ELIGIBILITY` | `BLOCKED_MODULUS_OUT_OF_TOLERANCE` | 异牌号且模量差超出容差 |
| `DISPATCH_ELIGIBILITY` | `BLOCKED_ZERO_GATE_STOCK` | 门控通过但库存为 0 |

**固化工艺不兼容的卷在任何情况下都不会被分配**，即使它在召回结果中排名第一。

## 3. 容差与两类卷
默认策略 `IssueDispatchPolicy`：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `modulus_tolerance_gpa` | 60.0 | 异牌号替代卷的模量差绝对值上限 |
| `resin_tolerance_pct` | 4.0 | 树脂含量百分点差绝对值上限（边界含等号） |
| `cure_temp_tolerance_c` | 15.0 | 固化温度差绝对值上限（边界含等号） |
| `require_process_tag_match` | true | 工艺标签必须命中 |

- `SAME_GRADE`：卷牌号与工位请求牌号完全一致（模量差记 0）。
- `SUBSTITUTE`：异牌号但三项容差全部满足。每条替代发料行强制标注
  `fiber_grade`（实际牌号）与 `modulus_delta_gpa`（相对请求牌号的带符号模量差），
  同时给出树脂/固化温度差。
- 牌号模量表沿用 SPEC.md：T300=230、T700=235、T800=294、T1000=294、M40J=377 GPa。
  例：T800 工位使用 T700 替代卷时标注 `T700, modulus_delta_gpa=-59.0`；
  M40J（Δ=+83）超出 60 GPa 容差被拦。

## 4. 裁决顺序（对召回排序波动免疫）
排序键只使用结构性属性，不含任何召回分数：

1. **硬分层**：所有 `SAME_GRADE` 边先于所有 `SUBSTITUTE` 边——同牌号卷不够时才补替代卷，
   两类卷混排不会因排序波动挤掉够用的同牌号卷。
2. **生命线优先**：若某卷是某工位「唯一合格卷」，该工位优先消费自己的生命线。
3. **生命线末位（对外工位）**：非生命线属主工位把该卷当作最后手段，避免分走
   别的工位唯一能用的卷；仅当生命线库存满足属主需求后仍有富余，才允许分流，
   且在 `contentions` 中记录 `diverted_to_stations` 与 `sole_station_code`。
4. 同桶内按合格选项数（选项少的优先）、模量偏差绝对值、工位码、卷码确定性决胜。
5. 库存按卷全局扣减，任何卷的发出总量不超过门控通过库存。

## 5. 缺额与守恒不变式
- 每工位输出 `required_rolls / allocated_rolls / shortage_rolls` 与状态
  （`FULLY_ISSUED` / `PARTIAL_SHORTAGE` / `NO_ELIGIBLE_ROLL`）。
- **候选卷全被拦下的工位仍按请求量报足缺额**，原因码：
  `SHORTAGE_ALL_CANDIDATES_GATE_BLOCKED`（工位兼容卷全部被门控拦截）或
  `SHORTAGE_NO_ELIGIBLE_ROLL`（无兼容/容差合格卷）。
- 严格守恒：`总分配 + 总缺额 = 总请求`，且逐卷 `发出量 ≤ 门控通过库存量`；
  违反时抛错而不是静默平账。

## 6. 台账与审计
发料行以 `RELEASED` 写入哈希链台账，原因码区分
`RELEASED_SAME_GRADE` / `RELEASED_TOLERANCE_SUBSTITUTE`；
门控禁发卷写 `BLOCKED_THAW` / `BLOCKED_COLD_CHAIN`。
`contentions` 给出每个共享/生命线卷的竞争工位、属主、分流去向与说明。
