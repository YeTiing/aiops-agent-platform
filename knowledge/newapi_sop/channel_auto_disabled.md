# New API 渠道被自动禁用（NewAPIChannelAutoDisabled）

## 现象

- Prometheus 告警 `NewAPIChannelAutoDisabled` 触发，标签里带 `channel_id`、`channel_name`、`model`。
- `newapi_channel_status_5m_max{channel_id="N"} == 3`，即渠道状态进入 `3=自动禁用`。
- 用户侧表现为：请求报 `当前分组上游负载已饱和` / `无可用渠道` / 直接 5xx。
- 控制台渠道列表该渠道显示红色，状态为"自动禁用"。

## 状态码语义（必须先搞清楚）

| status | 含义 | 谁会改它 |
|---|---|---|
| 1 | 启用 | 人工、New API 自动测试通过后 |
| 2 | 手动禁用 | **只有人工/被授权的自动化** |
| 3 | 自动禁用 | New API 自身的渠道测试失败时 |

**关键坑**：状态 `3` 会被 New API 后台的渠道自动测试任务**改回 `1`**。
所以自愈动作如果写 `3`，30~60 秒后会被系统自己翻转，看起来"恢复了"，
实际故障渠道又回到流量池。因此摘除动作必须写 `2`（手动禁用），不能写 `3`。

## 排查步骤

### 1. 确认是不是真的故障

```bash
# 看渠道最近错误分布（只读库）
SELECT channel_id, count(*) total,
       sum(case when type=5 then 1 else 0 end) errors,
       avg(use_time) avg_time, max(use_time) max_time
FROM logs
WHERE created_at >= now() - interval '10 minutes'
  AND channel_id = <CHANNEL_ID>
GROUP BY channel_id;
```

如果 `errors` 为 0 而状态是 3，说明是**上游瞬时抖动后自己恢复了**，
New API 还没重测。此时首选动作是触发测速（`newapi_test_channel`），
而不是摘除渠道。

### 2. 判断上游是否真的不可达

```bash
curl -sS -o /dev/null -w 'dns=%{time_namelookup} tcp=%{time_connect} tls=%{time_appconnect} ttfb=%{time_starttransfer} code=%{http_code}\n' \
  https://<UPSTREAM_HOST>/v1/models
```

关注：
- `time_namelookup > 1s` → DNS 问题，查 `/etc/resolv.conf`
- `time_connect` 超时 → 网络不通/被墙/安全组
- `time_appconnect` 慢 → TLS 握手问题或证书链过大
- `code=401/403` → key 失效，不是网络问题
- `code=429` → 上游限流，属于容量问题

### 3. 确认是否有健康备用渠道（切流前置条件）

```sql
SELECT id, name, status, models, weight
FROM channels
WHERE status = 1
  AND (models LIKE '%<MODEL_NAME>%' OR models = '' OR models IS NULL)
  AND id != <CHANNEL_ID>;
```

**铁律**：结果为空时**禁止自动摘除**。此时摘掉故障渠道等于让该模型彻底不可用，
必须降级为 L2 人工审批，由人决定是等上游恢复还是临时降级服务。

### 4. 检查是否被上游限流

```bash
docker logs --tail 200 new-api 2>&1 | grep -iE "rate.?limit|429|quota|insufficient"
```

## 处置方案

| 场景 | 动作 | 风险等级 |
|---|---|---|
| 上游已恢复，只是状态没重测 | `newapi_test_channel(channel_id)` | L1 |
| 上游确实故障，且有健康备用 | `newapi_disable_channel(channel_id)` → 写 status=2 | L1 |
| 上游故障但**无**备用渠道 | 人工决策，禁止自动摘除 | L2 |
| key 失效（401/403） | 更新渠道 key | L2 |

## 复检判据

执行后 45 秒复检：

```promql
newapi_channel_status{channel_id="<CHANNEL_ID>"}
newapi_stream_abnormal_rate{channel_id="<CHANNEL_ID>"}
```

- 渠道状态不再是 `3`
- 流式异常率 < 15%
- 整体 `probe_success` 探活正常

未达标 → 自动回滚（恢复 status=1，weight 按快照还原）+ 升级人工告警。

## 回滚

```bash
# 快照里记录了原 status / weight，回滚写回 1 与原 weight
curl -X POST http://aiops:8000/api/v1/incidents/<INCIDENT_ID>/rollback \
  -H "Authorization: Bearer <TOKEN>"
```

## 常见根因归类

1. **上游账号余额/配额耗尽** → 401/402，需充值或换 key
2. **上游封禁 IP** → 403 或连接超时，需换出口
3. **跨境链路抖动** → TTFB 突增，非永久性，测速可恢复
4. **渠道 key 被轮换** → 401，配置问题
5. **上游服务整体故障** → 5xx，只能等或切渠道
6. **model 名称拼写错误** → 404，配置问题（不会自动恢复，需改配置）
