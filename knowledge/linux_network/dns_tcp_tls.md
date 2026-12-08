# DNS / TCP / TLS 连通性排障

## 分层定位法

任何"连不上"的问题都按这四层逐个排除，不要跳层：

```
DNS 解析 → TCP 连接 → TLS 握手 → HTTP 响应
```

`probe_network` 工具会返回每一层的耗时，直接看哪一层异常。

## DNS 层

### 症状

- `no such host`
- `probe_dns_lookup_time_seconds > 1`
- 解析结果不符合预期（比如解析到了被墙的 IP）

### 排查

```bash
# 1. 用系统 resolver
getent hosts <DOMAIN>
dig +short <DOMAIN>

# 2. 换公共 DNS 对比
dig @8.8.8.8 +short <DOMAIN>
dig @1.1.1.1 +short <DOMAIN>
dig @223.5.5.5 +short <DOMAIN>

# 3. 看 resolv.conf
cat /etc/resolv.conf
```

### 判读

| 现象 | 根因 |
|---|---|
| 系统 DNS 失败，公共 DNS 成功 | 本机 resolver 问题 |
| 全部 DNS 都失败 | 域名不存在 / 上游 DNS 不可达 |
| 不同 DNS 返回不同 IP | DNS 污染 / 分区域解析 |
| 解析慢但能出结果 | resolver 超时重试，换更近的 DNS |

### 处置

改 `/etc/resolv.conf` 属于 L2（影响全局，需审批）。

```bash
# 临时验证（不改配置）
RES_OPTIONS="timeout:2 attempts:1" curl -sS https://<DOMAIN>/
```

## TCP 层

### 症状

- `connection refused` → 端口没监听/防火墙 reject
- `connection timed out` / `i/o timeout` → 包被丢弃（防火墙 drop / 路由不通）
- `no route to host` → 路由问题

### 排查

```bash
# 1. 端口是否通
nc -zv -w 5 <HOST> <PORT>
timeout 5 bash -c "cat < /dev/tcp/<HOST>/<PORT>" && echo open || echo closed

# 2. 抓包看是否发出 SYN、是否收到 SYN-ACK
tcpdump -i any -nn "host <HOST> and port <PORT>" -c 10

# 3. 路由
traceroute -T -p <PORT> <HOST>
mtr -T -P <PORT> --report <HOST>
```

### 判读

| tcpdump 现象 | 根因 |
|---|---|
| 只有 SYN，无 SYN-ACK | 对端防火墙 DROP / 路由黑洞 |
| 收到 RST | 对端端口未监听 / 防火墙 REJECT |
| SYN-ACK 但很慢 | 网络 RTT 高 |
| 重传 SYN | 丢包严重 |

## TLS 层

### 症状

- `x509: certificate signed by unknown authority` → CA 不受信
- `certificate has expired` → 证书过期
- `tls: handshake failure` → 协议版本/加密套件不匹配
- `TLS handshake timeout` → 握手阶段丢包或对端慢

### 排查

```bash
# 1. 看证书链与到期时间
openssl s_client -connect <HOST>:443 -servername <HOST> </dev/null 2>/dev/null \
  | openssl x509 -noout -dates -subject -issuer

# 2. 看支持的协议版本
openssl s_client -connect <HOST>:443 -tls1_2 </dev/null 2>&1 | head -5
openssl s_client -connect <HOST>:443 -tls1_3 </dev/null 2>&1 | head -5

# 3. 看完整握手耗时
curl -sS -o /dev/null -w 'tls=%{time_appconnect}\n' https://<HOST>/
```

### 处置

| 场景 | 动作 | 风险等级 |
|---|---|---|
| 证书 14 天内到期 | 续签（人工） | L2 |
| 证书已过期 | 立即续签 | L2 |
| 缺中间证书 | 补全 chain | L2 |
| 协议版本过旧 | 调 TLS 配置 | L2 |

## 常见组合故障

### 跨境访问超时

- 现象：DNS 正常、TCP SYN 无响应
- 根因：国际出口拥塞 / 被针对性阻断
- 处置：换线路/加中转，不是"重启服务"能解决的

### MTU 黑洞

- 现象：小包能通，大响应卡死（TLS 握手能过，HTTP 响应体收不全）
- 排查：`ping -M do -s 1472 <HOST>`
- 处置：调 MTU 或 MSS clamp

```bash
# 验证是否 MTU 问题
ping -M do -s 1472 -c 3 <HOST>
# 1444 能通但 1472 不通 → MTU 问题
```

### 单向 TLS / SNI 问题

- 现象：`curl https://IP/` 失败，`curl https://domain/` 成功
- 根因：服务端按 SNI 分流
- 处置：确保请求带正确 SNI（curl 默认会带）

## 复检判据

```promql
probe_success
probe_dns_lookup_time_seconds
probe_ssl_earliest_cert_expiry - time()
```

- `probe_success == 1`
- DNS < 1s
- 证书剩余 > 14 天
