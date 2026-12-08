# ulimit / 句柄耗尽 / TIME_WAIT 堆积

## 现象

- 告警 `HostFileDescriptorExhausted`：`node_filefd_allocated / node_filefd_maximum > 0.85`
- 应用日志出现 `too many open files`
- 随机 502，但重启后短暂恢复
- `ss -s` 显示 TIME_WAIT 数量几万

## 三个不同的问题，别混为一谈

| 问题 | 指标 | 根因 |
|---|---|---|
| 句柄耗尽 | `node_filefd_allocated` 接近上限 | 应用泄漏 fd 或 limit 太小 |
| 端口耗尽 | TIME_WAIT + 已用端口接近 `ip_local_port_range` 大小 | 短连接太多 |
| 连接数打满 | `somaxconn` / backlog 溢出 | 并发太高或上游不 accept |

## 一、句柄耗尽

### 排查

```bash
# 系统级
cat /proc/sys/fs/file-nr
# 输出：已分配  已释放(废弃)  上限

# 进程级
cat /proc/<PID>/limits | grep "open files"

# 哪个进程占最多
lsof -n 2>/dev/null | awk '{print $1}' | sort | uniq -c | sort -rn | head -10

# 该进程打开了哪些文件
ls -l /proc/<PID>/fd | wc -l
ls -l /proc/<PID>/fd | awk '{print $11}' | sed 's/[0-9]\+/N/g' | sort | uniq -c | sort -rn | head
```

### 判读

- `/proc/<PID>/fd` 数量持续增长且不下降 → **fd 泄漏**
- 数量稳定但接近 limit → limit 太小
- 大量指向同一个 socket / pipe → 连接未关闭

### 处置

```bash
# 临时提高（只对当前进程有效，重启失效）
prlimit --pid <PID> --nofile=65535:65535

# 永久：systemd 服务
# /etc/systemd/system/<svc>.service.d/limits.conf
[Service]
LimitNOFILE=65535

# 全局
# /etc/security/limits.conf
*  soft  nofile  65535
*  hard  nofile  65535
```

改全局配置属于 L2。fd 泄漏属于代码 bug，平台只能临时缓解。

## 二、TIME_WAIT 堆积

### 原理

主动关闭方会保留 TIME_WAIT 状态 2×MSL（Linux 默认 60 秒）。
高频短连接场景下，TIME_WAIT 会占满本地端口范围。

### 排查

```bash
ss -tan | awk 'NR>1 {print $1}' | sort | uniq -c | sort -rn
# 关注 TIME_WAIT 数量

# 本地端口范围
cat /proc/sys/net/ipv4/ip_local_port_range
# 输出示例：32768  60999  → 约 28000 个端口可用

# 活跃连接数对比
ss -tan state established | wc -l
```

如果 TIME_WAIT ≈ 28000 且 established 不高，就是端口耗尽。

### 处置

```bash
# 1. 允许复用 TIME_WAIT 端口（对客户端有效）
sysctl -w net.ipv4.tcp_tw_reuse=1

# 2. 扩大端口范围
sysctl -w net.ipv4.ip_local_port_range="1024 65535"

# 3. 减少 TIME_WAIT 时长（谨慎，可能影响乱序包处理）
sysctl -w net.ipv4.tcp_fin_timeout=15
```

**不要**设 `tcp_tw_recycle=1`：在 NAT 环境下会导致随机丢包，Linux 4.12 起已移除。

根本解法：**用连接池**。HTTP 客户端保持长连接，不要每个请求新建。

## 三、backlog 溢出

### 排查

```bash
nstat -az | grep -E "ListenOverflows|ListenDrops"
ss -lnt | head
```

`ListenOverflows > 0` 说明 accept 队列满了。

### 处置

```bash
sysctl -w net.core.somaxconn=65535
sysctl -w net.ipv4.tcp_max_syn_backlog=65535
```

同时要调 Nginx 的 `listen ... backlog=65535`。

## 复检判据

```promql
node_filefd_allocated / node_filefd_maximum
```

降到 0.85 以下算通过。

## 常见根因归类

1. **fd 泄漏**（忘记 close）→ 代码修复，平台只能临时提 limit
2. **短连接无池化** → 加连接池
3. **upstream keepalive 未开** → Nginx 配 `keepalive`
4. **limit 配置过小**（默认 1024）→ 提高
5. **DDoS / 大量半连接** → SYN flood，需上游清洗
6. **epoll 泄漏**（事件注册后未注销）→ 代码修复
