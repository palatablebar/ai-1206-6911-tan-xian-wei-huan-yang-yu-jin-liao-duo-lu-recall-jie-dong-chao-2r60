# 碳纤维环氧预浸料多路召回与解冻超期禁发联动 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：基于 Python 3.11 纯标准库与 SQLite WAL 事务存储，构建碳纤维环氧预浸料的多路召回、解冻寿命与冷库断链准入、去偏校准精排、整卷配额守恒分配与规则版本协同失效服务。
- 目标场景：复材铺层工艺师按纤维模量、树脂含量与热压罐固化工艺检索可用预浸料卷；系统实时拦截解冻超期及冷库断链料卷，生成可用料卷分配池与超期固化失效禁发单。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `prepreg_req_parser` | 全半角/温度单位归一与空值哨兵隔离 | `POST /api/parser/normalize` | `src/resin_prepreg_recall/prepreg_req_parser/service.py` | `tests/test_prepreg_req_parser.py` |
| `autoclave_lot_recall` | BM25/固化向量/铺层协同三路召回与分位数/RRF融合 | `POST /api/recall/fuse` | `src/resin_prepreg_recall/autoclave_lot_recall/service.py` | `tests/test_autoclave_lot_recall.py` |
| `thaw_expiry_gate` | UTC 半开计时窗校验、时段重叠检查与冷链超温禁发 | `POST /api/gate/check` | `src/resin_prepreg_recall/thaw_expiry_gate/service.py` | `tests/test_thaw_expiry_gate.py` |
| `resin_ips_scorer` | 有界 IPS 去偏、平移 LogSumExp 校准与自由能 OOD 拒识 | `POST /api/rank/score` | `src/resin_prepreg_recall/resin_ips_scorer/service.py` | `tests/test_resin_ips_scorer.py` |
| `roll_quota_balancer` | `Decimal` 最大余额法跨工位整卷配额守恒分配 | `POST /api/quota/balance` | `src/resin_prepreg_recall/roll_quota_balancer/service.py` | `tests/test_roll_quota_balancer.py` |
| `issue_order_dispatch` | 多工位发料单：同牌号硬分层、容差替代标注、生命线卷保护/分流与足额缺额 | `POST /api/issue-order/generate` | `src/resin_prepreg_recall/issue_order_dispatch/service.py` | `tests/test_issue_order_dispatch.py` |
| `thaw_rule_registry` | WAL 乐观锁规则换版/回滚与 `config_hash` 广播失效 | `POST /api/rules/publish` | `src/resin_prepreg_recall/thaw_rule_registry/service.py` | `tests/test_thaw_rule_registry.py` |
| `prepreg_trace_ledger` | SHA-256 哈希链放行/禁发台账与原子 JSON 导出 | `POST /api/ledger/export` | `src/resin_prepreg_recall/prepreg_trace_ledger/service.py` | `tests/test_prepreg_trace_ledger.py` |
| `prepreg_recall_eval` | Recall@K / NDCG@K / MRR 与禁发 F1 安全评测 | `POST /api/eval/run` | `src/resin_prepreg_recall/prepreg_recall_eval/service.py` | `tests/test_prepreg_recall_eval.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 整卷配额舍入尾差 | 各工位四舍五入后总分配卷数超出或低于库存上限 | 采用 28 位 `Decimal` 向下取整并按最大余数迭代重分配，末尾强制守恒校验 | `src/resin_prepreg_recall/roll_quota_balancer/service.py` | `tests/test_roll_quota_balancer.py::TestRollQuotaBalancer::test_largest_remainder_conservation` |
| 解冻到期瞬间与跨时区日志 | 闭区间放行到期瞬间，或 `+08:00`/`Z` 混写造成时段重叠漏检 | 统一转换至 UTC 并按严格左闭右开 `[thaw_start, expiry_end)` 判定与扫描时段冲突 | `src/resin_prepreg_recall/thaw_expiry_gate/service.py` | `tests/test_thaw_expiry_gate.py::TestThawExpiryGate::test_half_open_boundary_and_timezone_norm` |
| 并发换版与陈旧版本写入 | 旧版本号并发提交覆盖最新冷链规则导致超期料卷误放行 | SQLite WAL 开启 `BEGIN IMMEDIATE` 事务，校验 `expected_version` 并在冲突时回滚 | `src/resin_prepreg_recall/wal_storage.py` | `tests/test_thaw_rule_registry.py::TestThawRuleRegistry::test_stale_version_conflict_rejected` |
| 极端 Logits 与 OOD 工艺输入 | 大数值特征导致 `exp` 溢出 `NaN`，异常工艺参数获高置信放行 | 执行平移 LogSumExp 与 80 位 `Decimal` 基线核验，结合 Helmholtz 自由能阈值拒识 OOD | `src/resin_prepreg_recall/resin_ips_scorer/service.py` | `tests/test_resin_ips_scorer.py::TestResinIpsScorer::test_extreme_logits_parity_and_ood_reject` |
| 异构三路尺度差异与位置偏置 | BM25 量级垄断向量分数，尾部高质料卷长期被低曝光位淹没 | 采用通道内经验分位数校准与 RRF 秩融合，并在精排层引入有界 IPS 逆倾向加权 | `src/resin_prepreg_recall/autoclave_lot_recall/service.py` | `tests/test_autoclave_lot_recall.py::TestAutoclaveLotRecall::test_multiplier_scale_invariance` |
| 规则换版后下游缓存陈旧复用 | 门控、精排与台账继续读取旧版 `config_hash` 内存缓存 | 换版/回滚同步推进 `cache_epoch` 并广播失效三个下游模块缓存，写入失效审计表 | `src/resin_prepreg_recall/thaw_rule_registry/service.py` | `tests/test_thaw_rule_registry.py::TestThawRuleRegistry::test_broadcast_invalidation_across_consumers` |
| 空命中查询与全负样本评测集 | 直接除以真值数或 F1 分母触发 `ZeroDivisionError` | 拆分 `EVAL_OK`、`EMPTY_HITS`、`NO_RELEVANT_GT`、`EMPTY_BOTH` 并隔离全负样本切片 | `src/resin_prepreg_recall/prepreg_recall_eval/service.py` | `tests/test_prepreg_recall_eval.py::TestPrepregRecallEval::test_empty_hits_and_all_negative_safe` |

## 4. 核心一致性与工程不变式
- **模块 DAG 与零穿透边界**：8 个业务子包彼此独立，不交叉导入兄弟模块内部私有实现，仅通过顶层 `pipeline.py` 与各模块公开门面协同。
- **版本单调与缓存同步一致**：规则版本号严格单调递增，每次换版或回滚生成新的 `config_hash` 与 `cache_epoch`，同步清理门控、评分与台账缓存。
- **配额守恒与账本可验真**：已分配整卷总和严格等于 `min(requested_rolls, absorbable_cap)`；台账每条记录携带前一记录 SHA-256 摘要，支持逐条验真与 `os.replace` 原子落盘。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库单机离线实现，支持本地 CLI、单元测试与容器内 HTTP JSON 服务。
- 已知非目标范围：当前版本不接入车间 PLC 冷库实时总线、MES 扫码枪驱动及分布式多节点共识。
