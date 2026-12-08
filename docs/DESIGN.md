# 鲜蚕茧缫丝批次多路召回与禁调联动系统 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向丝绸厂鲜茧原料采购的纯 Python 3.11 标准库检索引擎，集多路异构召回、疫区与烘茧水分优先级裁决、IPS 去偏精排、茧包配额守恒切分、SQLite WAL 乐观锁策略换版与 SHA-256 哈希链审计于一体。
- 目标场景：丝绸厂原料采购员与产区检疫调度员在复杂季节品质要求、烘茧水分时效约束与产区疫害动态禁调下，检索合规鲜茧批次并下达可核验的调拨配额方案。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `cocoon_intent_lexer` | 解析春/秋茧季别、上车茧率、解舒率、含水上限与站号/调拨地 | `CLI recall` / `POST /api/cocoon/recall` | `src/silk_cocoon_recall/cocoon_intent_lexer/service.py` | `tests/test_cocoon_intent_lexer.py` |
| `reel_multi_hit` | 工艺词项、丝胶质量向量余弦、茧站履约库存三路召回与 RRF 融合 | `POST /api/cocoon/recall` | `src/silk_cocoon_recall/reel_multi_hit/service.py` | `tests/test_reel_multi_hit.py` |
| `blight_season_gate` | 微粒子病/僵病疫区禁调、霉变超湿、烘茧超时与等级匹配优先级仲裁 | `POST /api/cocoon/gate` | `src/silk_cocoon_recall/blight_season_gate/service.py` | `tests/test_blight_season_gate.py` |
| `silk_ips_ranker` | IPS 消除头部茧站曝光偏置、平移 Softmax 极值稳健校准与批不变性评分 | `POST /api/cocoon/recall` | `src/silk_cocoon_recall/silk_ips_ranker/service.py` | `tests/test_silk_ips_ranker.py` |
| `bale_quota_divider` | 最大余额法按茧站等级槽位切分鲜茧茧包配额并确保总量守恒 | `POST /api/cocoon/quota` | `src/silk_cocoon_recall/bale_quota_divider/service.py` | `tests/test_bale_quota_divider.py` |
| `silk_ban_registry` | SQLite WAL `BEGIN IMMEDIATE` 乐观锁发布/回滚禁调版并广播失效下游缓存 | `CLI ban` / `POST /api/ban/publish` / `POST /api/ban/rollback` | `src/silk_cocoon_recall/silk_ban_registry/service.py` | `tests/test_silk_ban_registry.py` |
| `cocoon_dispatch_log` | SHA-256 哈希链调拨审计台账、绑定 `config_hash` 缓存与原子 JSON 导出 | `GET /api/dispatch/chain` | `src/silk_cocoon_recall/cocoon_dispatch_log/service.py` | `tests/test_cocoon_dispatch_log.py` |
| `silk_eval_probe` | 离线计算 Recall@k、MRR、NDCG@k 并安全处理空相关集与全负样本桶 | `CLI eval` / `POST /api/eval/probe` | `src/silk_cocoon_recall/silk_eval_probe/service.py` | `tests/test_silk_eval_probe.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 同一批次同时命中疫区与超湿等多条拦截规则 | 裁决结果随代码或配置遍历顺序漂移 | 定义严格整数优先级表，收集全部命中规则后按优先级降序仲裁 | `src/silk_cocoon_recall/blight_season_gate/service.py` | `tests/test_blight_season_gate.py` |
| 三路召回异构分数量纲相差百倍 | 词项分值放大导致向量与库存两路完全失效 | 采用 RRF 秩倒数融合，只依赖每路内部排序位置而非原始分值尺度 | `src/silk_cocoon_recall/reel_multi_hit/service.py` | `tests/test_reel_multi_hit.py` |
| 极端质检 Logits 达到 `±500` 与混长短检疫序列拼批 | 指数溢出产生 `NaN/Inf`，或补零位置污染单条批打分 | 平移 `max(logits)` 计算 LogSumExp/Softmax；仅在 `valid_mask` 有效位独立归约 | `src/silk_cocoon_recall/silk_ips_ranker/service.py` | `tests/test_silk_ips_ranker.py` |
| 并发修改禁调策略或换版后下游命中旧缓存 | 陈旧提交覆盖新版本，或换版后仍放行新近封禁产区 | SQLite WAL `BEGIN IMMEDIATE` 校验单调版本号，更新 `config_hash` 并级联清空三模块缓存 | `src/silk_cocoon_recall/silk_ban_registry/service.py` | `tests/test_silk_ban_registry.py` |
| 茧包配额按权重切分出现整数舍入尾差 | 合计包数少于或多于采购目标总量 | 使用 `Decimal` 与最大余额法逐步配平至有效目标包数，并断言精确守恒 | `src/silk_cocoon_recall/bale_quota_divider/service.py` | `tests/test_bale_quota_divider.py` |
| 离线评测出现空相关集或全负样本检索池 | 分母为零触发异常或指标虚高 | 显式标注 `EMPTY_RELEVANT_SET`、`EMPTY_RETRIEVED_POOL`、`ALL_NEGATIVE_BUCKET` 状态码 | `src/silk_cocoon_recall/silk_eval_probe/service.py` | `tests/test_silk_eval_probe.py` |

## 4. 核心一致性与工程不变式
- **配置指纹与缓存一致性**：每次策略发布或回滚生成唯一的 SHA-256 `config_hash`，所有缓存结果均以 `config_hash` 为键并接收 `silk_ban_registry` 主动失效广播。
- **整数配额守恒**：在可用库存充足前提下，分配到各茧站槽位的茧包之和严格等于请求目标包数；库存不足时严格等于可调拨总供给。
- **审计链防篡改与原子导出**：台账每条记录携带 `prev_hash` 与内容哈希 `entry_hash`，导出采用临时文件写入 + `os.fsync` + `os.replace`。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库实现，完全离线运行，不依赖第三方包、外网服务或硬件传感器总线。
- 当前种子数据集覆盖 8 个代表性茧站批次，支持通过 HTTP JSON API 或 CLI 传入自定义批次与规则策略。
