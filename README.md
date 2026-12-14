# AIOps 智能监控排障与分级自愈平台

面向云原生与 AI 网关的**独立旁路** AIOps 平台：80% 通用底座 + 20% 可插拔业务插件。
首个落地场景是零侵入接入运行中的 New API 多模型网关。

> 设计依据：[`ANALYSIS.md`](ANALYSIS.md)（设计评审与实现决策）
> Docker 隔离：[`ISOLATION.md`](ISOLATION.md)（本机另有项目共用 Docker，必须读）

---

## 它解决什么

| 痛点 | 平台做法 |
|---|---|
| 发现慢 | 四层指标采集（业务/网关/网络/主机）+ 22 条告警规则 |
| 排障累 | Agent 自动取证：Prometheus、网络分层探测、容器日志、主机资源、RAG |
| 处置风险高 | L0 只读全自动 / L1 低危可逆自动+复检+回滚 / L2 高危强制审批 |
| 幻觉不可信 | 每条根因必须引用实时工具证据或 SOP 原文，无证据则显式拒答 |

**五条硬设计**：

1. **观测与业务解耦** —— 旁路部署，被监控网关全挂，平台依然在线。
2. **零侵入** —— 不改 New API 源码，靠只读库 + Exporter + 探活接口。
3. **风险等级不由模型决定** —— Policy Engine 硬编码判定，模型只负责"建议动作"。
4. **证据链强制** —— 无证据不下结论；RAG 相关度不足直接拒答。
5. **一切变更可回滚** —— 变更前必落快照；destructive 动作先落隔离区副本。

---

## 架构

```
                被监控业务侧（New API，零侵入）
   Nginx ──► New API 容器 ──► MySQL/PG(只读) + Redis
      │            │                 │
      ▼            ▼                 ▼
  Nginx日志      /api/status     newapi-exporter
  Exporter       Blackbox        (渠道状态/耗时/流式异常/Token)
      └────────────┴─────────────────┘
                   │ Prometheus Pull 15~30s
                   ▼
   ┌──────────────────────────────────────────────────────┐
   │              AIOps 平台（独立项目）                    │
   │  Prometheus ──► Alertmanager ──► Webhook              │
   │                                    │                  │
   │  FastAPI 网关 + Redis 指纹去重（防风暴）                 │
   │                    │                                  │
   │  LangGraph 状态机（PostgreSQL Checkpointer）            │
   │   ├── router      意图路由 qa / diagnose               │
   │   ├── diagnose    ReAct 多步取证（L0 只读工具并发）      │
   │   ├── plan        根因 + 处置方案                       │
   │   ├── classify    Policy Engine 硬编码 L0/L1/L2        │
   │   ├── L1          执行 → 复检 → 失败自动回滚            │
   │   ├── L2          interrupt 挂起 → 飞书/Web 审批       │
   │   └── report      工单落库 + 一键沉淀知识库              │
   │                                                       │
   │  PostgreSQL(pgvector) · Redis · Grafana · Vue3 控制台  │
   └──────────────────────────────────────────────────────┘
```

---

## 快速开始

### 方式 A：本地跑通（不需要 Docker）

后端在 `AIOPS_ENV=dev` 下用 SQLite + 内存 KV + 内存向量库，零外部依赖。

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 灌知识库
.\.venv\Scripts\python.exe -m scripts.seed_knowledge --dir ..\knowledge

# 演示一条完整工单（渠道自动禁用 → L1/L2 → 复检 → 回滚）
.\.venv\Scripts\python.exe -m scripts.demo_incident --scenario channel --wait 3

# 起服务
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 18000 --reload
# → http://127.0.0.1:18000/docs
```

跑测试（103 项，全链路覆盖）：

```powershell
cd backend
.\.venv\Scripts\python.exe -m pytest -q
```

### 方式 B：Docker 全栈

```powershell
cp .env.example .env
# 编辑 .env：至少设置 AIOPS_API_TOKEN

# 先做隔离自查（本机还有其他 Docker 项目）
pwsh scripts\check-isolation.ps1

# 基础栈（PG + Redis + Prometheus + Alertmanager + Blackbox + Grafana + 平台）
docker compose -p zephyr-aiops up -d

# 需要主机/容器指标时追加
docker compose -p zephyr-aiops --profile monitoring up -d

# 接 New API 时追加（先在 .env 填 NEWAPI_DB_URL 只读账号）
docker compose -p zephyr-aiops --profile newapi up -d
```

入口：

| 服务 | 地址 |
|---|---|
| 控制台 | http://localhost:18080 |
| 后端 API 文档 | http://localhost:18000/docs |
| Grafana | http://localhost:13000 |
| Prometheus | http://localhost:19090 |
| Alertmanager | http://localhost:19093 |

> 端口全在 1xxxx 段，与同机其他项目的默认端口完全错开，详见 [`ISOLATION.md`](ISOLATION.md)。

---

## 风险分级矩阵

| 级别 | 权限边界 | 典型动作 | 触发前提与熔断 |
|---|---|---|---|
| **L0** 只读诊断 | 全自动、无审批 | 查 Prometheus、查只读日志、网络探测、查 RAG | 单工具超时 10s；日志 ≤50 行/8KB；工具调用 ≤8 次 |
| **L1** 低危自愈 | 自动执行 + 复检 + 失败回滚 + 事后通知 | 摘除故障渠道、触发渠道测速、清理过期归档日志、清理缓存 Key | 切流前必须验证同模型有 ≥1 健康备用渠道；同对象 30min 冷却；执行前必落快照 |
| **L2** 高危变更 | interrupt 挂起 + 人工审批 | 重启容器、恢复渠道、禁用最后渠道、改配置/自定义命令 | 审批卡片含根因+证据+精确动作+影响面；15min 超时自动拒绝 |

**分级是代码决定的，不是模型说了算**：

- 风险等级定义在 [工具注册表](backend/app/mcp_servers/registry.py)，`l0_definitions()` 只把只读工具暴露给 LLM。
- 判定在 [Policy Engine](backend/app/agent/policy.py)，模型输出的 `risk_level` 被完全忽略。
- 11 条铁律由 [test_policy_invariants.py](backend/tests/test_policy_invariants.py) 锁定。

### 自愈闭环（Verify & Rollback）

```
确定 L1 动作（如禁用渠道 A）
  → Pre-Check 硬校验（无备用渠道？降级 L2）
  → 保存快照（渠道 A: status=3, weight=10）
  → 执行（白名单接口，无任意 shell 注入）
  → 等待 45s 冷却
  → 复检 Prometheus + 探活
      ├ 恢复 → 标记已自愈 → 通知
      └ 未恢复/恶化 → 按快照自动回滚 → 升级人工告警
```

---

## 关键实现决策

设计文档有 12 处实现级空白，其中 4 处会导致线上误动作。完整分析见 [`ANALYSIS.md`](ANALYSIS.md)，这里只列最关键的：

| 问题 | 决策 |
|---|---|
| New API `status=3` 会被它自己的测试任务翻回 `1` | L1 摘除统一写 `status=2`（手动禁用）；写 `1` 只允许 L2 |
| Redis 去重会吞掉 resolved，工单卡在 firing | 指纹锁只作用于 firing；resolved 走独立 key 并释放锁 |
| 删日志/删 Key 不可回滚 | L1 分 `reversible`/`destructive`；destructive 先落隔离区副本，做不到就降 L2 |
| 审批接口无鉴权 | 全量 Bearer Token；审批人身份只从 token 取，不信 body |
| `recursion_limit=8` 太紧 | 提到 20，真实成本闸门改为"工具调用 ≤8 次" |
| 审批在另一个进程恢复不了图 | `thread_id = incident_id`，checkpointer 持久化 interrupt |

### 开发中修掉的两个真实缺陷

1. **切流铁律被整体跳过**：`_ACTION_CHECKS` 的键是动作语义（`disable_channel`），代码却用工具名（`newapi_disable_channel`）匹配，导致"无健康备用渠道禁止自动摘除"这条最重要的保护从未执行。改为 `action_type` 优先、工具名兜底。
2. **reversible 动作被误判为 destructive**：带 `action_type` 的 L1 动作全被施加"必须落隔离区副本"校验，导致所有 L1 自愈永久降级 L2、永不自动执行。改为仅 `semantics == destructive` 才做该校验。

---

## 目录结构

```
aiops-agent-platform/
├── ANALYSIS.md               设计评审：12 处空白与决策
├── ISOLATION.md              Docker 隔离规范（必读）
├── docker-compose.yml        全栈编排（name: zephyr-aiops）
├── deploy/
│   ├── prometheus/           prometheus.yml + alerts.yml(22 条) + targets/
│   ├── alertmanager/         分组/抑制/webhook
│   ├── blackbox/             HTTP/DNS/TCP/TLS 探针
│   ├── grafana/              数据源 + 看板 provisioning
│   └── postgres/init.sql     pgvector + 全部表 + HNSW 索引
├── exporters/newapi_exporter/ 只读业务指标采集器
├── backend/
│   ├── app/
│   │   ├── main.py           FastAPI 入口 + lifespan
│   │   ├── config.py         全部可调参数
│   │   ├── db.py             PG/SQLite 双支持
│   │   ├── redis_client.py   Redis/内存双实现
│   │   ├── agent/            state/graph/nodes/policy/verifier/prompts/llm
│   │   ├── mcp_servers/      registry + 通用运维 + New API 插件
│   │   ├── rag/              chunker/embedder/ingest/retriever
│   │   ├── services/         audit/alert_dedup/notifier
│   │   ├── models/           orm + schemas
│   │   └── api/              webhook/chat/approvals/incidents/metrics
│   ├── tests/                103 项测试
│   └── scripts/              seed_knowledge / demo_incident
├── frontend/                 Vue 3 控制台（工单/审批/对话排障）
├── knowledge/                RAG 种子文档
└── scripts/                  check-isolation.ps1 / simulate_alert.sh
```

---

## API

| 方法 | 路径 | 功能 |
|---|---|---|
| POST | `/api/v1/webhook/alertmanager` | 接告警，指纹去重后异步拉图 |
| POST | `/api/v1/chat/stream` | 对话排障（SSE：route/evidence/plan/verify/report） |
| POST | `/api/v1/chat` | 同步版（调试用） |
| GET | `/api/v1/incidents`、`/{id}` | 工单列表 / 证据链详情 |
| POST | `/api/v1/approvals/{id}` | 审批回调，唤醒 interrupt 断点 |
| GET | `/api/v1/approvals/pending` | 待审批列表 |
| POST | `/api/v1/incidents/{id}/rollback` | 一键回滚 |
| POST | `/api/v1/incidents/{id}/export-kb` | 沉淀为知识库文档 |
| GET | `/metrics` | 平台自身指标（Prometheus） |
| GET | `/api/v1/self-metrics` | MTTR / 自愈成功率 JSON |

全部 `/api/v1/**` 需要 `Authorization: Bearer $AIOPS_API_TOKEN`。

---

## 上线建议顺序

1. **`AIOPS_EXECUTE_MODE=plan` 跑一周** —— 所有写操作只出方案不执行，校验诊断准确率。
2. 检查 `/api/v1/self-metrics` 与 Grafana：证据覆盖率、误报率、工具超时率。
3. 打开 `execute` 但只放开 L1，L2 继续人工。观察 `aiops_remediation_total{result="rollback"}`。
4. 回滚率稳定低于 10% 后，再考虑自动化 L2 的低危子集。
5. 任何时候怀疑异常就 `AIOPS_KILL_SWITCH=true` —— 立即停止所有写操作，只出报告。

---

## 环境变量

见 [`.env.example`](.env.example)，关键项：

| 变量 | 说明 |
|---|---|
| `AIOPS_EXECUTE_MODE` | `plan`（只出方案）/ `execute`（允许执行） |
| `AIOPS_KILL_SWITCH` | `true` 时拒绝一切写操作 |
| `AIOPS_API_TOKEN` | 所有 API 的访问令牌 |
| `LARK_SIGN_SECRET` | 飞书回调签名校验（生产必填） |
| `NEWAPI_DB_URL` | New API **只读**账号连接串（MySQL/PG 都支持） |
| `LLM_API_KEY` | 为空时进入规则模式（仍可出报告） |
| `EMBEDDING_BASE_URL` | 为空时用本地哈希向量降级 |
| `VERIFY_WAIT_SECONDS` | 自愈后复检等待（默认 45s） |

---

## 测试

```
tests/test_api.py                20 项  鉴权/去重/审批/工单/指标
tests/test_audit_fixes.py        15 项  审计与边界修复回归
tests/test_policy_invariants.py  14 项  11 条安全铁律
tests/test_policy.py             12 项  工具注册完整性 / 风险等级 / 超时
tests/test_rag.py                12 项  切片/错误码/混合检索/拒答/幂等
tests/test_lark_and_alerts.py    10 项  飞书签名/卡片审批/告警处理
tests/test_graph_flow.py          6 项  qa / diagnose / L2 interrupt+resume / 自动回滚
tests/test_llm_resilience.py      5 项  LLM 容错/收口/并发审计步号
tests/test_observability.py       5 项  自监控指标与可观测性
tests/test_bugfixes.py            4 项  日志隔离区回滚/并发审批原子锁/异步恢复/条件路由
                                  ────
                                 103 项
```

全部在 dev 模式（SQLite + 内存 KV）跑通，不需要 Docker、不需要真实 LLM、不需要 Prometheus。
