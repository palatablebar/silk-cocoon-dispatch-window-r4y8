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
| `cocoon_intercept_order` | 鲜蚕茧召回拦截单：禁调时窗半开区间碰撞裁决、等待+运程计入抵厂耗时与烘茧时限、临期等原批/调替补决策、内容指纹幂等重试与禁调换版失效重算 | `CLI intercept` / `POST /api/cocoon/intercept-order` / `GET /api/cocoon/intercept-orders` | `src/silk_cocoon_recall/cocoon_intercept_order/service.py` | `tests/test_cocoon_intercept_order.py` |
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
| 在途批次运程与禁调时窗相交，或等待禁调解除后抵厂仍晚于备料截止/超烘茧时限 | 撞窗批次被错误入围；等待高解舒春茧挤占缫丝备料；超时批次污染去偏排序 | 时窗按半开 `[起点,终点)` 几何求交，在途撞窗硬拦截；计划撞窗可重排至终点解除；`抵厂耗时=等待+运程` 叠加 `drying_hours_elapsed` 校验烘茧时限，不合格者不进入 IPS 池；原批等待不可行时按 IPS 排名改调替补，全不可行返回 `NO_FEASIBLE_BATCH` | `src/silk_cocoon_recall/cocoon_intercept_order/service.py` | `tests/test_cocoon_intercept_order.py` |
| 同一拦截请求重试，或禁调规则发布/回滚后旧单仍被采购引用 | 重试产生不同去向/重复单据；回滚后旧拦截单失效却仍执行 | 订单号与指纹由全部启运安排+规则内容 SHA-256 派生，纯函数无时钟/随机；SQLite 以活跃 `order_id` 幂等回放；`SilkWorkflow` 在 publish/rollback 成功后将全部 `ISSUED` 单据置 `INVALIDATED`，重算生成新签发 | `src/silk_cocoon_recall/cocoon_intercept_order/service.py` / `silk_workflow.py` / `silk_wal_db.py` | `tests/test_cocoon_intercept_order.py` |

## 4. 核心一致性与工程不变式
- **配置指纹与缓存一致性**：每次策略发布或回滚生成唯一的 SHA-256 `config_hash`，所有缓存结果均以 `config_hash` 为键并接收 `silk_ban_registry` 主动失效广播。
- **拦截单确定性与失效重算**：拦截单 `order_id = IO-<SHA-256(全部启运安排+时窗+截止+规则绑定+候选)[:12]>`；启运安排与规则不变时，任意重试（纯函数重算或存储幂等回放）的 `batch_id → disposition` 去向映射完全一致。禁调版本发布/回滚后，既有 `ISSUED` 拦截单统一置 `INVALIDATED`（记录 `invalidated_reason`），下一次请求按当前 `config_hash/version` 重算并签发新行；回滚恢复相同规则内容时，重算去向与旧版一致。
- **时窗与耗时口径**：禁调时窗为半开区间 `[start_at, end_at)`（起点生效、终点解除）；在途批次（`depart_at <= as_of` 或显式 `in_transit`）运程区间与窗有正重叠即 `BAN_WINDOW_COLLISION`，不得入围且不进入 IPS 排序；计划中批次撞窗可将启运重排到 `end_at`，其 `arrival_offset_hours = wait_hours + transit_hours` 计入抵厂耗时，烘茧累计 `drying_hours_elapsed + arrival_offset_hours > min(policy.drying_limit_hours, batch.drying_max_hours)` 的批次不参与去偏排序。
- **整数配额守恒**：在可用库存充足前提下，分配到各茧站槽位的茧包之和严格等于请求目标包数；库存不足时严格等于可调拨总供给。
- **审计链防篡改与原子导出**：台账每条记录携带 `prev_hash` 与内容哈希 `entry_hash`，导出采用临时文件写入 + `os.fsync` + `os.replace`。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库实现，完全离线运行，不依赖第三方包、外网服务或硬件传感器总线。
- 当前种子数据集覆盖 8 个代表性茧站批次，支持通过 HTTP JSON API 或 CLI 传入自定义批次与规则策略。
