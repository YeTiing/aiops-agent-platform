# 设计评审与实现决策（ANALYSIS）

> 对象：`C:\Users\Lenovo\Desktop\设计文档.md`（通用 AIOps 智能监控排障与分级自愈平台）
> 结论：**架构方向可行，可以开工**。文档在"分层、风险分级、闭环"上讲得比绝大多数同类方案清楚；
> 但有 12 处实现级空白（有的会导致线上误动作，不只是"没写细节"），下面逐条给出问题、后果、以及我采用的默认值。
> 所有"我采用的默认"都落在代码与 `.env` 里，要改只改一处。

---

## 一、文档本身是自洽的（不用动）

- 观测与业务解耦、零侵入、L0/L1/L2、证据链强约束 —— 这四条原则互相不冲突，且能落到代码结构上。
- 目录规划（`backend/app/{api,agent,mcp_servers,rag,services,models}`）与职责边界对得上，直接采用。
- 表设计（`incidents` / `tool_audit_logs` / `remediation_actions` / `rag_documents` / `rag_chunks`）覆盖了审计与回滚的最小闭环，直接采用并补字段。

---

## 二、必须澄清的实现级问题（12 条）

### A. 会造成"线上误动作"的问题（高危）

**A1. `status=3` 与 L1"摘除渠道"会互相打架。**
New API 的渠道状态：`1=启用 / 2=手动禁用 / 3=自动禁用`。`3` 是 New API 自己探测失败打的标记，
后台的渠道自动测试任务会把它**改回 1**。如果 L1 自愈也用 `status=3` 或直接置 `1→3`，
30–60 秒后复检可能"看起来好了"，其实是 New API 自己恢复了，而故障渠道又被放回流量。
→ **决策**：L1 摘除一律写 `status=2`（手动禁用，New API 不会自动翻回）；
写 `status=1` 只允许作为人工"恢复渠道"动作（L2）。`policy.py` 里硬编码这条。

**A2. 告警去重会和 Alertmanager 自己的分组重复抑制叠加，并吞掉 resolved。**
Alertmanager 已有 `group_interval / repeat_interval`；再叠一层 Redis 300s TTL 指纹锁，
会出现「故障已恢复但 resolved 通知被锁住」→ 工单永远停在 firing。
→ **决策**：Redis 指纹锁只作用于 `status=firing`；`resolved` 走独立 key（`alert:resolved:{fp}`）
且只做"合并通知"，不做丢弃；同时把 Alertmanager 的 `repeat_interval` 设为 4h、`group_interval` 5m，
让去重窗口（300s）落在 group_interval 内部，不再双重裁剪。

**A3. 快照回滚对"已删除的数据"不可逆。**
L1 里"清理 >30 天归档日志 / 清理异常缓存 Key"——删了就是删了，`before_snapshot` 只能记
"删了什么"，回滚时无法还原内容。
→ **决策**：把 L1 动作分两类：
- `reversible`（改状态：渠道 status/weight）→ 允许自动执行 + 自动回滚；
- `destructive`（删日志/删 key）→ 执行前强制落一份快照副本（日志走 `mv` 到 `quarantine/`，
  Redis key 先 `DUMP` 存 DB），回滚 = 从隔离区搬回。做不到副本的动作，直接降级 L2。
`remediation_actions.before_snapshot` 存 `{mode: "state"|"quarantine", payload: ...}`。

**A4. 审批接口没有鉴权。**
`POST /api/v1/approvals/{incident_id}` 如果能被任意人调用，等于把 L2 高危动作的闸门敞开。
→ **决策**：所有 `/api/v1/**` 走 `X-AIOps-Token`（`.env: AIOPS_API_TOKEN`）；
飞书卡片回调额外校验 `X-Lark-Signature`（HMAC-SHA256 + timestamp，5 分钟防重放）。
审批人身份从 token 映射表取，不信 body 里的 `approver`。

### B. 会导致"跑不起来/跑不对"的问题（中危）

**B1. `recursion_limit=8` 太紧。**
ReAct 一轮"思考+工具"至少吃 2 个 super-step，并发 3 个工具再加 plan/report 节点，
8 步会在正常排障里触顶，直接 `GraphRecursionError`。
→ **决策**：`recursion_limit=20`，同时用「工具调用总次数 ≤ 8」做真正的成本闸门（在 policy 层计数，
超限强制进 plan 节点做"证据不足"结论）。成本上限管工具数，不管图步数。

**B2. `interrupt()` 恢复必须有稳定的 `thread_id`，文档没规定。**
审批回调是**另一个 HTTP 请求、另一个进程**，拿不到原图的 thread_id 就无法 `Command(resume=...)`。
→ **决策**：`thread_id = incident_id`（固定），checkpointer 用 `AsyncPostgresSaver`，
审批回调走 `graph.ainvoke(Command(resume={"decision": ...}), config={"configurable": {"thread_id": incident_id}})`。
`incidents.status` 同步维护 `pending_approval`，Web/飞书两边看到同一状态。

**B3. `newapi-stream_abnormal_rate` 没有阈值定义。**
"长耗时但低输出 Token"是启发式，不定义就是噪声制造机。
→ **决策**：定义在 exporter 里并可配：
`duration_ms > 20000 AND completion_tokens < 50 AND (type=2 消费成功) AND status_code 缺失` 计入异常；
分母 = 同窗口同渠道的成功请求数；窗口 5 分钟；小于 20 个样本不计算（避免小样本 100%）。
告警阈值 `> 15%` 且样本 ≥ 20。

**B4. Token 速率基线的"基线"没定义。**
`> 基线 3 倍` 需要基线来源。
→ **决策**：用 Prometheus 自身 `avg_over_time(newapi_tokens_rate[1h]) offset 1h` 做基线（纯 PromQL 实现，
不引入额外存储），并在 pod 重启后给 30 分钟冷启动豁免。

**B5. RAG 的 embedding 模型、RRF 的 k、拒答阈值都没定。**
→ **决策**：`bge-m3`（1024 维，中文运维语料表现稳）走 OpenAI 兼容端点（`.env: EMBEDDING_BASE_URL`），
也可切 `text-embedding-3-large`；RRF `k=60`；Rerank 用 `bge-reranker-v2-m3`，缺省降级为 RRF 分数直排；
拒答阈值 `rerank_score < 0.35` 且 BM25 无命中 → 显式拒答并提示"知识库无覆盖该报错码"。

**B6. 前端 Vue 3 还是 Streamlit 没定。**
→ **决策**：交付 **Vue 3 + Vite + TS** 控制台（文档首选，且审批卡片的实时性 SSE 更好做），
不写 Streamlit。理由：审批是核心交互，需要长连接 + 状态回写，Streamlit 的重跑模型会打断这个流程。

### C. 观测链路的精度问题（低危但影响可信度）

**C1. 5 分钟聚合 vs 15–30s 抓取会"抹平"秒级抖动。**
渠道被自动禁用后又被恢复，5 分钟聚合看不出尖峰。
→ **决策**：exporter 同时暴露两个口径：`newapi_channel_status`（瞬时，每次抓取重查，`LIMIT` 索引友好）
和 `newapi_channel_status_5m_max`（窗口内最大值，用于告警）。告警用后者。

**C2. `HostResourceCritical` 只看宿主机，看不到容器 OOM。**
→ **决策**：补一条 `ContainerOOMKilled`：`increase(container_oom_events_total[10m]) > 0`，
并且 cAdvisor 用 `profiles: [monitoring]` 可选启（宿主机没装时不会卡住 compose）。

**C3. New API 的 `logs` 表可能非常大，"强制走时间索引"这句要落到 SQL。**
→ **决策**：exporter 所有查询都带 `WHERE created_at >= now() - INTERVAL ...` 且强制
`idx_logs_created_at`（`init` 里给出 `CREATE INDEX CONCURRENTLY` 建议），单次查询超时 8s，
超时就把 `newapi_exporter_up=0` 暴露出去，而不是返回 0（**返回 0 会让告警误判"恢复正常"**）。

---

## 三、采用的关键参数（默认值，全部可配）

| 项 | 值 | 位置 |
|---|---|---|
| 告警去重窗口 | 300s（仅 firing） | `redis_client.py` / `.env` |
| L1 冷却期 | 1800s / 同对象 | `services/alert_dedup.py` |
| 单工具超时 | 10s | `mcp_servers/registry.py` |
| 工具调用上限 | 8 次 / 工单 | `agent/policy.py` |
| 图 recursion_limit | 20 | `agent/graph.py` |
| 日志返回行数 | ≤ 50 行 / ≤ 8KB | `base_ops_mcp.py` |
| 自愈复检等待 | 45s（可配 30–60） | `agent/verifier.py` |
| L2 审批超时 | 15 min → 自动 reject | `agent/nodes.py` |
| 回滚触发 | 复检失败 或 指标恶化 > 20% | `agent/verifier.py` |
| 流式异常判据 | >20s 且 <50 completion_tokens | `newapi_exporter` |
| RAG Top-K / RRF k | 5 / 60 | `rag/retriever.py` |
| 拒答阈值 | rerank < 0.35 且 BM25 无命中 | `rag/retriever.py` |

---

## 四、文档没写、但必须补的工程内容（我补上）

1. **鉴权与审计**：API Token、飞书签名校验、`tool_audit_logs` 全量落库（含耗时与结果摘要哈希）。
2. **可降级的开发模式**：`AIOPS_ENV=dev` 时用 SQLite + 内存 Redis + 内存向量库，
   让整个后端**不依赖 Docker** 就能 `pytest` 跑通；`prod` 才连 PG/Redis/pgvector。
   （原因：本机 Docker daemon 常停，本地验证不能被它卡住。）
3. **New API 双库方言**：New API 用 MySQL 或 PG 的都有，exporter 与 MCP 都用 SQLAlchemy Core 双支持。
4. **dry-run 与 kill switch**：`AIOPS_EXECUTE_MODE=plan|execute`，`plan` 只出方案不执行；
   `AIOPS_KILL_SWITCH=1` 时所有 L1/L2 动作直接拒绝执行（只出报告）。生产上线第一步先跑 `plan`。
5. **知识库种子**：`knowledge/newapi_sop`（401/402/429/502/524/流式中断）、
   `knowledge/linux_network`（DNS/TCP/TLS/ulimit/TIME_WAIT/磁盘）写成可直接入库的 Markdown。
6. **本地一键演示**：`scripts/demo_incident.py` 造一条完整工单，不需要真的接线上网关。

---

## 五、落地顺序（本仓库按此推进）

1. 基础设施层：compose / Prometheus / Alertmanager / Blackbox / Grafana / PG init / newapi-exporter
2. 后端骨架：config / db / redis / ORM / schemas
3. 采集与工具层：MCP servers（L0 只读 + L1/L2 写）、registry、policy
4. Agent 层：state / nodes / graph / verifier / prompts
5. RAG：chunker / ingest / retriever
6. API 层：webhook / chat(SSE) / approvals / incidents / metrics
7. 前端控制台 + 知识库种子 + 脚本
8. 测试与一键验证（`pytest` + dev 模式全链路）
