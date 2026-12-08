> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 碳纤维环氧预浸料多路召回与解冻超期禁发联动 (`resin_prepreg_recall`)

面向复材铺层工艺师的碳纤维环氧预浸料纯标准库多路检索、解冻剩余寿命与冷库断链拦截、IPS 位置去偏排序、卷数配额守恒分配与版本审计后端系统。

## 目录结构

- `src/resin_prepreg_recall/prepreg_req_parser/`：碳纤维模量（T300/T700/T800/T1000/M40J）、树脂含量（%）、固化温度（℃/℉）与空值哨兵校验
- `src/resin_prepreg_recall/autoclave_lot_recall/`：工艺词项 BM25 + 固化窗口向量 + 铺层兼容协同三路召回、分位数校准与 RRF 秩融合
- `src/resin_prepreg_recall/thaw_expiry_gate/`：严格左闭右开 `[thaw_start, expiry_end)` UTC 解冻寿命校验、时段重叠检测与冷库超温断链拦截
- `src/resin_prepreg_recall/resin_ips_scorer/`：有界 IPS 位置去偏、平移 LogSumExp 温度缩放校准与 Helmholtz 自由能 OOD 拒识
- `src/resin_prepreg_recall/roll_quota_balancer/`：基于 `Decimal` 最大余额法跨工位与批号分配预浸料整卷配额，保证总卷数守恒
- `src/resin_prepreg_recall/issue_order_dispatch/`：多工位发料单裁决，同牌号优先、容差替代标注牌号与模量差、唯一生命线卷保护/分流审计与足额缺额上报（见 [docs/SPEC-ISSUE-ORDER.md](docs/SPEC-ISSUE-ORDER.md)）
- `src/resin_prepreg_recall/thaw_rule_registry/`：SQLite WAL `BEGIN IMMEDIATE` 乐观锁规则换版/回滚与 `config_hash` 广播失效
- `src/resin_prepreg_recall/prepreg_trace_ledger/`：SHA-256 哈希链放行/禁发台账与 `os.replace` 原子 JSON 快照导出
- `src/resin_prepreg_recall/prepreg_recall_eval/`：Recall@K / Precision@K / NDCG@K / MRR 与禁发 F1 离线评测（含空命中与全负样本防护）

## 本地运行与测试（Python 3.11 纯标准库）

```bash
# 运行全量单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行基线演示（召回 -> 门控 -> IPS排序 -> 规则换版失效 -> 原子台账导出）
PYTHONPATH=src python3 -m resin_prepreg_recall.cli demo

# 运行脏数据与退化场景演示（空值哨兵、边界过期、冷链超温、OOD 拒识、空命中评测）
PYTHONPATH=src python3 -m resin_prepreg_recall.cli degraded

# 从检索入口生成多工位发料单（配卷、容差替代、缺额与争用审计）
PYTHONPATH=src python3 -m resin_prepreg_recall.cli issue-order --input sample_data/issue_order_request.json

# 启动 HTTP JSON API（容器映射端口 19411:8000）
PYTHONPATH=src python3 -m resin_prepreg_recall.cli serve --host 0.0.0.0 --port 8000
```

## 容器部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19411/healthz
curl -s http://127.0.0.1:19411/routes
```
