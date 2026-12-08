# 401 / 402 / 403 / 429 错误码处置

## 错误码语义

| 码 | Array/上游含义 | New API 场景含义 |
|---|---|---|
| 401 | Unauthorized | key 无效/过期/被轮换；渠道 key 填错 |
| 402 | Payment Required | 上游余额不足；New API 用户额度耗尽 |
| 403 | Forbidden | 上游封 IP / 模型无权限 / 区域限制 |
| 429 | Too Many Requests | 上游限流；New API 全局限流触发 |

## 401 Unauthorized

### 排查

```bash
# 直接用渠道 key 打上游，绕开 New API
curl -sS -o /dev/null -w '%{http_code}\n' \
  https://<UPSTREAM>/v1/models \
  -H "Authorization: Bearer <CHANNEL_KEY>"
```

- 仍 401 → key 本身失效（被轮换/删除/填错）
- 返回 200 → New API 侧的 key 配置有问题（比如多空格、换行）

### 高频原因

1. **key 前后有空格或换行**（复制粘贴最常见）
2. **key 被上游轮换**（OpenAI 改密码后旧 key 失效）
3. **渠道类型选错**（把 Azure key 填进 OpenAI 渠道）
4. **base_url 填错**，请求打到了错误的鉴权端点

### 处置

改配置属于 L2，需要人工确认新 key 后修改。**不要自动改 key。**

## 402 Payment Required

### 排查

```bash
curl -sS https://<UPSTREAM>/dashboard/billing/credit_grants \
  -H "Authorization: Bearer <KEY>"
```

### 处置

充值是人工动作。平台应做的：
1. 确认是余额问题后，把该渠道摘除（L1，前提是有备用）
2. 发高优先级通知给负责人

## 403 Forbidden

### 排查

```bash
# 看是否 IP 被封
curl -sS https://<UPSTREAM>/v1/models -H "Authorization: Bearer <KEY>" -v 2>&1 | head -30
```

关注响应体里的错误信息：
- `country, region, or territory not supported` → 区域限制，需换出口 IP
- `Your account is not authorized` → 账号权限问题
- 无明确信息 + 连接被重置 → 大概率 IP 被封

### 处置

换出口 IP / 换渠道属于 L2。

## 429 Too Many Requests

### 排查

```promql
# 看是否单渠道限流
sum by (channel_id) (rate(newapi_requests_rate[5m]))
```

看响应头 `retry-after` 和 `x-ratelimit-remaining-requests`。

### 处置

1. **短期**：摘除被限流渠道（L1，有备用时）或降低并发
2. **长期**：加渠道、升套餐、加请求队列做平滑

## 复检判据

```promql
sum(rate(newapi_requests_rate{status="error"}[5m]))
newapi_channel_status
```

## 通用原则

- 4xx 里 **401/402/403 是配置/账号问题，不会自愈**，不要用"等一等再复检"的判据
- **429 是容量问题**，可能自愈，但也可能持续
- **只要出现 4xx 集中爆发，先怀疑配置变更**（最近有没有人改过渠道）
