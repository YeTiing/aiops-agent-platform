# 流式中断 / 长耗时低输出（NewAPIStreamTimeoutSpike）

## 现象

- 告警 `NewAPIStreamTimeoutSpike`：`newapi_stream_abnormal_rate > 0.15` 且样本 ≥ 20。
- 定义：`duration_ms > 20000` 且 `completion_tokens < 50` 且请求类型为消费（type=2）。
  典型表现是"连上了、开始返回、但中途断掉"。
- 用户侧表现为：SSE 流式回复中途卡住、前端一直转圈、最后显示"网络错误"。
- Nginx 侧同时出现 499（客户端主动断开）或 504（网关超时）。

## 关键区分：499 vs 504

| 状态码 | 含义 | 谁的问题 |
|---|---|---|
| 499 | 客户端主动断开连接 | 客户端等不及，通常是**上游首字节太慢** |
| 504 | 网关等待上游超时 | Nginx `proxy_read_timeout` 到点 |
| 502 | 上游拒绝连接/进程挂了 | 上游服务不可用 |

499 占比高说明用户等不了，根因往往在**首字节时间（TTFT）**；
504 占比高说明上游确实没在规定时间内产够数据。

## 排查步骤

### 1. 分层定位：是网络慢还是模型慢

```bash
# 首字节分解
curl -sS -N -o /dev/null -w \
  'dns=%{time_namelookup} tcp=%{time_connect} tls=%{time_appconnect} ttft=%{time_starttransfer} total=%{time_total}\n' \
  -X POST https://<GATEWAY>/v1/chat/completions \
  -H "Authorization: Bearer <KEY>" \
  -H "Content-Type: application/json" \
  -d '{"model":"<MODEL>","stream":true,"messages":[{"role":"user","content":"ping"}]}'
```

判读：
- `ttft` 很大但 `tcp/tls` 正常 → 上游模型侧慢（排队/推理慢）
- `tcp` 阶段就慢 → 网络层
- `tls` 阶段慢 → TLS 握手/证书链问题

### 2. 看 Nginx 上游耗时分布

```bash
# upstream_response_time 的 P95
awk '{print $NF}' /var/log/nginx/access.log | sort -n | tail -100 | head -1
```

或直接查 Prometheus：

```promql
histogram_quantile(0.95, sum by (le) (rate(nginx_upstream_response_time_bucket[5m])))
```

### 3. 确认是否单渠道问题

```promql
# 按渠道看异常率，定位是单个渠道还是全局
newapi_stream_abnormal_rate
```

- 只有 1 个渠道异常 → 该渠道上游问题，可摘除
- 全部渠道异常 → 网关/Nginx/网络公共链路问题，**不要摘渠道**

### 4. 检查 Nginx 超时配置

```nginx
proxy_read_timeout 300s;    # 流式必须给足，默认 60s 会截断长回答
proxy_send_timeout 300s;
proxy_buffering off;        # 流式必须关闭缓冲，否则前端收不到增量
proxy_cache off;
```

`proxy_buffering on` 是流式断裂最常见的原因之一：Nginx 攒够 buffer 才发，
前端看起来"卡住"。必须 `off`。

### 5. 检查是否有 Cloudflare 等中间层

CF 免费版有 100 秒的 524 限制。长回答必然被切断。

- 现象：`524` 状态码，且总是大约 100 秒后断开
- 处置：给流式接口单独走非 CF 的域名，或升级 CF 套餐

## 处置方案

| 场景 | 动作 | 风险等级 |
|---|---|---|
| 单渠道异常，有备用 | 摘除该渠道 | L1 |
| 全局异常（Nginx 配置问题） | 修改 `proxy_buffering` / 超时 | L2 |
| 全局异常（CF 524） | 换域名/改配置 | L2 |
| 上游限流 | 降并发/加渠道 | L2 |

## 复检判据

```promql
newapi_stream_abnormal_rate
sum(rate(nginx_http_requests_total{status="499"}[5m])) 
  / sum(rate(nginx_http_requests_total[5m]))
```

- 异常率 < 15%
- 499 占比 < 10%

## 常见根因归类

1. **Nginx `proxy_buffering on`** → 流式被缓冲，前端收不到增量
2. **`proxy_read_timeout` 太短**（默认 60s）→ 长回答被切断
3. **CF 100 秒限制** → 524
4. **上游模型推理慢** → TTFT 高，需要换更快的模型或降低 max_tokens
5. **渠道上游限流** → 429 后重试导致长时间等待
6. **客户端网络差** → 用户侧断开，499 高但服务端正常
