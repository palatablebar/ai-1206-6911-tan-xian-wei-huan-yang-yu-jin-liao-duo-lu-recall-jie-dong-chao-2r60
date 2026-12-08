# 碳纤维环氧预浸料多路召回与解冻超期禁发联动 规格契约

## 1. 数据契约与物理范围
- **工位编码 (`station_code`)**：字符串类型，保留前导零（如 `"001"`、`"007"`），禁止整型转换丢失前导零。
- **纤维模量等级 (`fiber_grade`)**：标准化为 `T300` (230 GPa)、`T700` (235 GPa)、`T800` (294 GPa)、`T1000` (294 GPa)、`M40J` (377 GPa)。
- **树脂含量 (`resin_content_pct`)**：浮点百分比，有效工艺区间 `[18.0, 65.0]`。
- **固化温度 (`cure_temp_c`)**：摄氏度浮点值，华氏度输入自动换算为 `(F - 32) * 5 / 9`，有效工艺区间 `[60.0, 260.0]`。
- **空值哨兵清单**：`""`, `"-"`, `"--"`, `"n/a"`, `"na"`, `"null"`, `"none"`, `"nan"`, `"未知"`, `"待定"`, `"暂缺"`, `"无"`；命中哨兵时显式标记在 `sentinel_fields` 中并按缺省错误码拦截，严禁静默转为 `0.0`。

## 2. 核心数学公式与数值容限
- **经验分位数校准与 RRF 融合**：
  - 通道内中位秩分位数：$q(x_i) = \frac{\text{avg\_rank}(x_i)}{N - 1} \in [0, 1]$（$N=1$ 时取 `1.0`），对任意正倍率缩放严格不变。
  - RRF 融合得分：$\text{RRF}(d) = \sum_{c \in \{\text{bm25}, \text{cosine}, \text{collab}\}} \frac{w_c}{k + \text{rank}_c(d)}$，默认 $k = 60$。
- **有界 IPS 位置纠偏与平移 LogSumExp**：
  - 曝光倾向度：$p(\text{pos}) = \max(p_{\text{floor}}, \text{pos}^{-0.72})$，IPS 权重 $w_{\text{ips}} = 1 / p(\text{pos})$。
  - 温度缩放平移 LogSumExp：给定缩放后 Logit $s_i = z_i / \tau$ 与 $m = \max_i s_i$，计算 $\text{LSE} = m + \ln \sum_i \exp(s_i - m)$；与 80 位 `Decimal` 参考实现最大绝对误差 $< 10^{-9}$。
- **Helmholtz 自由能 OOD 拒识**：
  - $E(x) = -\tau \cdot \text{LogSumExp}_{c}\left(-\frac{1}{2\tau}\sum_{d}\left(\frac{x_d - \mu_{c,d}}{\sigma_d}\right)^2\right)$；当 $E(x) > \theta_{\text{ood}}$ 或含非有限数值时触发 `OOD_FREE_ENERGY_EXCEEDED`。
- **整卷配额守恒公式**：
  - 采用 28 位 `Decimal` 向下取整并按最大余数分配剩余卷数，总分配卷数严格满足 $\sum_i a_i = \min(R_{\text{req}}, \sum_{\ell} \min(\text{stock}_\ell, \sum_{s} \text{cap}_{s,\ell}))$。

## 3. 时间窗、版本并发与原因码约定
- **解冻半开计时窗**：所有时间均转 UTC；当且仅当 $\text{thaw\_start} \le t_{\text{eval}} < \text{expiry\_end}$、无重叠解冻日志片段且冷库温度/断链时长在规则阈值内时允许放行。
- **乐观锁版本表**：`thaw_rule_active` 通过 SQLite `BEGIN IMMEDIATE` 原子校验 `expected_version`，冲突时返回 `409 Conflict` (`StaleRuleVersionError`)。
- **标准拦截/状态原因码**：
  - `ALLOWED_ACTIVE_THAW`、`BLOCKED_THAW_EXPIRED`、`BLOCKED_NOT_THAWED_YET`、`BLOCKED_INVALID_THAW_WINDOW`、`BLOCKED_OVERLAPPING_THAW_RECORDS`、`BLOCKED_FREEZER_TEMP_EXCURSION`、`BLOCKED_COLD_CHAIN_BROKEN`、`OOD_FREE_ENERGY_EXCEEDED`、`EVAL_OK`、`EMPTY_HITS`、`NO_RELEVANT_GT`、`EMPTY_BOTH`。
