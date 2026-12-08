# silk_cocoon_recall 规格与数据契约规范

## 1. 核心数据契约

### 1.1 采购意图契约 (`ProcurementIntent`)
- `request_id: str`：采购单号（缺省自动生成确定性哈希编号）
- `season: CocoonSeason`：枚举值 `SPRING | AUTUMN | LATE_AUTUMN | SUMMER | ANY`
- `min_reelable_rate: float`：上车茧率下限，区间 `[0.0, 1.0]`，百分比输入（如 `90%`）自动折算为 `0.90`
- `min_unwinding_rate: float`：解舒率下限，区间 `[0.0, 1.0]`
- `max_moisture_pct: float`：含水率上限（百分比值，如 `13.0` 表示 `13.0%`），合法区间 `(0.0, 40.0]`
- `station_codes: tuple[str, ...]`：指定茧站编号列表（如 `("ZJ-NX-01", "JS-DT-06")`）
- `destination_mill: str`：调拨目的地丝绸厂名称
- `target_bales: int`：目标采购鲜茧茧包数（正整数）
- `sericin_preference: tuple[float, ...]`：6 维丝胶质量目标向量 `[丝长, 解舒度, 洁净度, 净度, 丝胶溶度, 强力]`

### 1.2 鲜茧批次候选 (`CocoonBatchCandidate`)
- `batch_id: str`、`station_code: str`、`region_code: str`、`season: str`、`grade: str`
- `reelable_rate: float`、`unwinding_rate: float`、`moisture_pct: float`
- `drying_hours_elapsed: float`、`drying_max_hours: float`
- `epidemic_diseases: tuple[str, ...]`：检出蚕病代码集合（`PEBRINE`, `MUSCARDINE`, `GRASSERIE`）
- `available_bales: int`、`fulfillment_ratio: float`、`exposure_count: int`、`position_index: int`
- `sericin_vector: tuple[float, ...]`（6 维浮点）、`quality_features: tuple[float, ...]`（变长质检序列）

### 1.3 拦截单契约 (`cocoon_intercept_order`)
- 时间轴统一为小时坐标：数值即小时；ISO-8601 按 `2026-01-01T00:00:00Z` 折算；`HH:MM` 按当日小时；`"4h"/"30m"` 为时长。
- `BanTimeWindow(start_at, end_at)`：禁调时窗，半开区间 `[start_at, end_at)`——起点生效、终点解除。
- `ShipmentArrangement(depart_at?, transit_hours, wait_hours=0, in_transit?)`：启运安排；`depart_at` 缺省时 `depart = as_of + wait_hours`；`in_transit` 缺省按 `depart_at <= as_of` 推断。
- `InterceptBatchInput`：在 1.2 批次字段上增加 `role ∈ {ORIGINAL, SUBSTITUTE, CANDIDATE}` 与 `shipment`。
- `InterceptOrderRequest`：`request_id`、`destination_mill`、`as_of`、`prep_deadline?`、`prep_slack_hours`、`ban_window?`、`original_batch_id?`（缺省取 `role=ORIGINAL`）、`decision_mode=FEASIBILITY`、阈值与 `rules`（可由活动禁调版本 `QuarantinePolicy` 绑定 `version/config_hash`）、非空 `candidates`（`batch_id` 唯一）。
- `InterceptOrderLine` 去向词表：`WAIT_ORIGINAL`、`DISPATCH_ORIGINAL`、`SUBSTITUTE_SELECTED`、`SUBSTITUTE_STANDBY`、`STANDBY`、`ORIGINAL_DEFERRED`、`BAN_WINDOW_COLLISION`、`DRYING_LIMIT_EXCEEDED`、`EPIDEMIC_QUARANTINE`、`MOLD_MOISTURE_REJECT`、`GRADE_MISMATCH_REJECT`、`PREP_DEADLINE_MISSED`；每行携带等待/运程/抵厂耗时、计划到厂、烘茧累计与限值、截止余量、`ranking_eligible/rank/final_rank_score` 与 `selected`。
- `InterceptOrder`：`order_id = "IO-" + sha256(规范化全部决策输入)[:12].upper()`、`fingerprint`、`decision ∈ {WAIT_ORIGINAL, DISPATCH_ORIGINAL, DISPATCH_SUBSTITUTE, NO_FEASIBLE_BATCH}`、`selected_batch_id`、`config_hash/ban_version`、`lines`、`ranking`、`counts`、持久化字段 `issue_seq/status(ISSUED|INVALIDATED)/replayed/created_at/invalidated_reason`。

## 2. 核心数学公式与数值容限

### 2.1 三路异构召回 RRF 融合
三路独立评分：
1. 工艺词项匹配分 $S_{\text{lex}}(q, d)$：基于语料 IDF 与工艺词条长度归一匹配。
2. 丝胶质量余弦相似度：
   $$S_{\text{vec}}(q, d) = \frac{\mathbf{u}_q \cdot \mathbf{v}_d}{\max(\|\mathbf{u}_q\|_2 \|\mathbf{v}_d\|_2, \epsilon)}$$
3. 茧站实时履约分 $S_{\text{inv}}(q, d)$：融合可用茧包满足度、履约率、上车茧率与解舒率。

RRF 融合公式（默认 $k = 60$）：
$$\text{RRF}(d) = \sum_{c \in \{\text{lex}, \text{vec}, \text{inv}\}} \frac{w_c}{k + \text{rank}_c(d)}$$
任意单一通道原始分值乘以正常数 $\alpha > 0$ 后，其通道内名次 $\text{rank}_c(d)$ 不变，因此融合排序保持不变。

### 2.2 禁调仲裁显式优先级
规则优先级严格定义为整数全序：
- `EPIDEMIC_QUARANTINE`: `100`
- `MOLD_MOISTURE_REJECT`: `80`
- `DRYING_TIMEOUT_REJECT`: `60`
- `GRADE_MATCH`: `20`

无论规则以何种顺序求值或传入，裁决取最高优先级规则作为 `winning_rule`。

### 2.3 IPS 去偏、平移 LogSumExp 与批不变性
- 截断逆倾向权重：
  $$w_i = \min\left(\frac{1}{\max(p_i, p_{\min})}, w_{\max}\right)$$
- 平移 LogSumExp 与 Softmax（温度 $T > 0$，$m = \max_j z_j$）：
  $$\text{LSE}(z) = m + T \ln \sum_{j} \exp\left(\frac{z_j - m}{T}\right), \quad q_i = \frac{\exp((z_i - m)/T)}{\sum_j \exp((z_j - m)/T)}$$
- 数值容限：在 `[-500.0, +500.0]` 极端 Logits 下相对 `decimal.Decimal`（50 位有效数字）高精度参考绝对误差 `< 1e-6`。
- 批不变性：单条样本 `batch=1` 与混长短补零拼批 `batch=N`（仅聚合 `valid_mask == True` 位）每条样本特征打分差异 `< 1e-6`。

### 2.4 最大余额法配额守恒
使用 `decimal.Decimal` 计算精确理论配额 $s_i = T_{\text{eff}} \cdot \frac{w_i}{\sum_j w_j}$，取整数基数 $\lfloor s_i \rfloor$ 后按小数余额 $(s_i - \lfloor s_i \rfloor)$ 降序逐包补齐，且受单站 `max_available_bales` 上限约束，确保：
$$\sum_i b_i = T_{\text{eff}} = \min\left(T_{\text{target}}, \sum_i \text{cap}_i\right)$$

### 2.5 离线评测与退化状态码
- `OK`：正常计算 `Recall@k`、`MRR`、`NDCG@k`。
- `EMPTY_RELEVANT_SET`：标注相关集为空，指标返回 `0.0` 并计入 `empty_relevant_count`。
- `EMPTY_RETRIEVED_POOL`：召回结果池为空，指标返回 `0.0` 并计入 `empty_retrieved_count`。
- `ALL_NEGATIVE_BUCKET`：相关集非空且召回非空，但命中数为 `0`，`Recall@k = 0.0`、`NDCG@k = 0.0` 并计入 `all_negative_count`。

### 2.6 拦截单时窗、抵厂耗时与等待/替补裁决
- **时窗碰撞**：禁调窗 $W=[s,e)$（$s$ 起点生效、$e$ 终点解除），批次运程区间 $J=[d,a]$，$a=d+t$（$t$ 为运程）。正重叠判定：
  $$\operatorname{collide}(J,W)=\min(a,e)-\max(d,s)>\varepsilon,\quad \varepsilon=10^{-9}\text{h}.$$
  仅端点接触（$a=s$ 或 $d=e$）不碰撞。`in_transit` 批次（显式标记或 $d\le as\_of$）碰撞即 `BAN_WINDOW_COLLISION`，不得入围且不进入 IPS 池；未在途的计划碰撞批次可重排等待：
  $$d'=\max(d,e),\quad w'=\max(0,d'-as\_of),\quad a'=d'+t.$$
- **抵厂耗时与烘茧时限**：抵厂耗时（自决策时刻到厂）$L=a'-as\_of$，对未来启运计划恒有 $L=w'+t$（等待+运程）。烘茧累计：
  $$D_{\text{total}}=h_{\text{elapsed}}+\max(0,L)\le D_{\max}=\min(D_{\text{policy}},h_{\max})$$
  不满足则 `DRYING_LIMIT_EXCEEDED`，该批次不参与去偏排序。
- **备料截止**：计划可行要求 $a'\le D_{\text{prep}}-S_{\text{slack}}$（无截止约束时跳过），余量 $\text{slack}=D_{\text{prep}}-a'$。
- **裁决全序**：先复用 2.2 门禁（疫害 > 超湿 > 烘茧 > 等级），再按时窗硬碰撞、烘茧、截止过滤；进入 IPS 去偏排序的集合恰为 `gate_allowed ∧ ¬hard_collision ∧ drying_ok`。原批可行（排序合格且按时）时：若其计划经等待重排则 `WAIT_ORIGINAL`（留住高解舒春茧），否则 `DISPATCH_ORIGINAL`；原批不可行时，在按时的 IPS 排名批次中按 `(final_rank_score 降序, batch_id 升序)` 取首位替补，输出 `DISPATCH_SUBSTITUTE`；无可行批次输出 `NO_FEASIBLE_BATCH`。
- **确定性与失效**：`order_id`/指纹仅由请求与规则绑定（`config_hash, version`）决定，不含时钟与随机量；存储层对同一活跃 `order_id` 的重试幂等回放。禁调发布/回滚成功后，工作流将全部 `ISSUED` 单据置 `INVALIDATED`；重算生成新签发行，回滚恢复相同规则内容时去向映射与旧单一致。
