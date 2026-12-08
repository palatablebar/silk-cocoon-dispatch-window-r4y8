> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# silk_cocoon_recall · 鲜蚕茧缫丝批次多路召回与烘茧水分及产区疫害禁调联动系统

纯 Python 3.11 标准库实现的丝绸厂原料采购检索引擎（端口 `19612`）。系统围绕鲜茧入厂前的**采购意图词法解析、三路异构召回 RRF 融合、产区疫害与烘茧水分优先级裁决、IPS 逆倾向去偏与批不变性评分、最大余额茧包配额分配、SQLite WAL 乐观锁禁调换版以及 SHA-256 哈希链审计台账**构建。

## 子包结构

- `cocoon_intent_lexer`：解析春茧/秋茧、上车茧率、解舒率下限、含水率上限、站号与调拨目的地。
- `reel_multi_hit`：工艺词项、丝胶质量向量余弦、茧站履约库存三路召回与 RRF 秩融合。
- `blight_season_gate`：疫区禁调 > 霉变超湿 > 烘茧超时 > 等级匹配的顺序无关优先级仲裁。
- `silk_ips_ranker`：逆倾向加权（IPS）去偏、平移 LogSumExp/Softmax 极值稳定计算与拼批不变性打分。
- `bale_quota_divider`：基于最大余额法按蚕站等级槽位切分鲜茧茧包配额并严格保持总量守恒。
- `silk_ban_registry`：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观锁发布/回滚禁调版本，更新 `config_hash` 并广播失效下游缓存。
- `cocoon_intercept_order`：鲜蚕茧召回拦截单（批次去向）引擎——禁调时窗 `[起点,终点)` 碰撞裁决（在途撞窗不得入围）、等待+运程计入抵厂耗时并校验烘茧时限、临期等待原批 vs IPS 去偏替补的确定性决策、内容指纹订单号与重试幂等、禁调换版后旧单失效重算（SQLite 持久化）。
- `cocoon_dispatch_log`：SHA-256 哈希链审计台账，绑定 `config_hash` 缓存，支持 `fsync + os.replace` 原子 JSON 导出。
- `silk_eval_probe`：离线计算 Recall@k、MRR、NDCG@k，安全处理空相关集与全负样本桶。

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 子命令

```bash
PYTHONPATH=src python3 -m silk_cocoon_recall.cli demo
PYTHONPATH=src python3 -m silk_cocoon_recall.cli degraded
PYTHONPATH=src python3 -m silk_cocoon_recall.cli recall --query "春茧 上车茧率>=90% 解舒率>=74% 含水率<=12.5% 调往杭州丝厂 100包" --top-k 6
PYTHONPATH=src python3 -m silk_cocoon_recall.cli ban state
PYTHONPATH=src python3 -m silk_cocoon_recall.cli intercept --input sample_data/intercept_order_request.json
PYTHONPATH=src python3 -m silk_cocoon_recall.cli eval --cases sample_data/silk_eval_cases.json --k 5
```

拦截单示例（等待禁调结束留住高解舒春茧）：

```bash
PYTHONPATH=src python3 -m silk_cocoon_recall.cli intercept \
  --input sample_data/intercept_order_request.json
# 临期切换替补场景：
PYTHONPATH=src python3 -m silk_cocoon_recall.cli intercept \
  --input sample_data/intercept_order_switch.json
```

### 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m silk_cocoon_recall.server
# 或使用 Docker Compose 映射 19612:8000
docker compose up --build -d
curl http://127.0.0.1:19612/healthz
curl http://127.0.0.1:19612/routes
```

## HTTP 接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务健康检查与当前生效禁调版本 |
| `GET` | `/routes` | 路由清单与参数说明 |
| `POST` | `/api/cocoon/recall` | 意图解析 + 三路 RRF 召回 + 禁调仲裁 + IPS 精排 |
| `POST` | `/api/cocoon/gate` | 独立执行产区疫害、霉变超湿与烘茧超时裁决 |
| `POST` | `/api/cocoon/quota` | 最大余额法鲜茧茧包配额切分 |
| `POST` | `/api/cocoon/intercept-order` | 生成召回拦截单：时窗碰撞、抵厂耗时/烘茧时限、等原批或调替补、确定性重试 |
| `GET` | `/api/cocoon/intercept-order?order_id=` | 查询单张拦截单及其批次去向 |
| `GET` | `/api/cocoon/intercept-orders` | 列出拦截单签发/失效状态 |
| `GET` | `/api/ban/state` | 查询当前 SQLite WAL 禁调版本与历史列表 |
| `POST` | `/api/ban/publish` | 乐观锁发布新禁调版本并刷新下游缓存 |
| `POST` | `/api/ban/rollback` | 乐观锁回滚至历史禁调策略快照 |
| `POST` | `/api/eval/probe` | 离线评估 Recall@k、MRR、NDCG@k 与空集统计 |
| `GET` | `/api/dispatch/chain` | 查询并校验 SHA-256 调拨审计哈希链 |
