# 网关 502 / 504（NewAPIGateway5xxSpike）

## 现象

- 告警 `NewAPIGateway5xxSpike`：Nginx 502/504 占比 > 5%。
- 用户侧直接看到 `502 Bad Gateway` 或 `504 Gateway Time-out`。
- 高优先级：这是**入口层不可用**，影响面是全部用户。

## 502 vs 504 的根本区别

| 状态码 | 语义 | 根因方向 |
|---|---|---|
| 502 | 网关收到上游的**非法响应**或**连接失败** | 上游进程挂了 / 端口不通 / 上游返回了垃圾 |
| 504 | 网关**等不到**上游响应就超时 | 上游太慢 / 上游死锁 / 网络丢包 |
| 503 | 上游明确拒绝（服务不可用） | 上游主动降级 |
| 499 | 客户端先断开了 | 客户端等不及 |

先分清这两个，处置方向完全不同：
- 502 去查**上游进程还在不在**
- 504 去查**上游为什么慢**

## 排查步骤

### 1. 确认网关自身是否活着

```bash
curl -sS -o /dev/null -w '%{http_code} %{time_total}\n' http://127.0.0.1/api/status
```

如果 `/api/status` 也 502，说明问题在网关到上游这一段，不是网关进程本身。

### 2. 确认上游容器状态

```bash
docker ps -a --filter name=new-api --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
docker inspect -f '{{.State.Status}} restarts={{.RestartCount}} oom={{.State.OOMKilled}}' new-api
```

关注：
- `Status: Restarting` → 崩溃循环，看日志
- `OOMKilled: true` → 内存不足被杀，需要调 limit 或查内存泄漏
- `RestartCount` 突增 → 反复崩溃

### 3. 看容器日志的错误行

```bash
docker logs --tail 200 --since 10m new-api 2>&1 | grep -iE "error|fatal|panic|oom"
```

常见：
- `dial tcp: i/o timeout` → 上游网络
- `connection reset by peer` → 上游主动断
- `too many open files` → 句柄耗尽
- `EOF` → 上游提前关闭

### 4. 检查句柄与连接数

```bash
cat /proc/sys/fs/file-nr
ss -s
ss -tan | awk '{print $1}' | sort | uniq -c | sort -rn | head
```

关注 TIME_WAIT 数量。TIME_WAIT 堆积到几万会耗尽本地端口，
表现就是随机 502（`cannot assign requested address`）。

调优：
```bash
sysctl -w net.ipv4.tcp_tw_reuse=1
sysctl -w net.ipv4.ip_local_port_range="1024 65535"
sysctl -w net.core.somaxconn=65535
```

### 5. 检查 Nginx 自身错误日志

```bash
tail -200 /var/log/nginx/error.log | grep -E "upstream|connect\(\)|timed out"
```

关键行：
- `connect() failed (111: Connection refused)` → 上游没监听
- `upstream timed out (110: Connection timed out)` → 网络不通
- `no live upstreams` → 健康检查全挂

## 处置方案

| 场景 | 动作 | 风险等级 |
|---|---|---|
| 上游容器挂了 | `restart_container` | L2 |
| 上游 OOM | 调 limit + 重启 | L2 |
| 上游慢但活着 | 查慢查询/降并发，不重启 | L2 |
| 网关自身配置错 | 改 Nginx 配置 | L2 |
| 句柄耗尽 | 调 sysctl + reload | L2 |

**注意**：502/504 期间**不要**做渠道摘除。网关层故障时业务层指标是失真的
（请求根本没到业务层），基于失真指标做切流会误伤健康渠道。

## 复检判据

```promql
sum(rate(nginx_http_requests_total{status=~"50[24]"}[5m]))
  / sum(rate(nginx_http_requests_total[5m]))
probe_success
```

- 5xx 占比 < 5%
- `probe_success == 1`

## 常见根因归类

1. **上游 OOMKilled** → 容器被内核杀，查内存 limit
2. **上游进程崩溃** → 看 panic 日志
3. **句柄/端口耗尽** → `too many open files` / TIME_WAIT 堆积
4. **网络分区** → 上游不可达，tcp 连接超时
5. **DNS 解析失败** → `no such host`
6. **上游返回超大响应导致 Nginx 缓冲区溢出** → 调 `proxy_buffer_size`
