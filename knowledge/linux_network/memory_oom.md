# 内存告警与 OOMKilled

## 现象

- 告警 `HostMemoryCritical`：内存使用率 > 85%
- 告警 `ContainerOOMKilled`：`increase(container_oom_events_total[10m]) > 0`
- 容器反复重启，`docker inspect` 显示 `OOMKilled: true`
- 系统日志 `Out of memory: Killed process <PID> (<name>)`

## 先分清三类内存

| 类型 | 含义 | 满了会怎样 |
|---|---|---|
| 宿主机物理内存 | 整机 RAM | 触发内核 OOM killer，随机杀进程 |
| cgroup limit | 容器配额 | 只杀该容器内的进程 |
| swap | 交换分区 | 不 OOM 但极慢 |

**容器 OOM 和宿主机 OOM 处置完全不同**：
- 容器 OOM → 看 limit 是否合理 + 应用是否泄漏
- 宿主机 OOM → 看谁在吃内存 + 是否该限制

## 排查步骤

### 1. 宿主机内存分布

```bash
free -h
cat /proc/meminfo | head -20

# 按进程排序
ps aux --sort=-%mem | head -15

# 更精确的 RSS 统计
smem -tk 2>/dev/null | tail -20
```

### 2. 容器内存

```bash
docker stats --no-stream --format \
  'table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.CPUPerc}}'

# 看 limit 配置
docker inspect -f '{{.Name}} limit={{.HostConfig.Memory}} oom_killed={{.State.OOMKilled}}' \
  $(docker ps -aq)
```

### 3. 判断是否泄漏

```bash
# 每隔 10 秒采样，观察 RSS 是否单调增长
for i in {1..10}; do
  ps -o pid,rss,comm -p <PID>
  sleep 10
done
```

RSS 持续增长不回落 → 泄漏。锯齿状（涨了会被 GC/回收）→ 正常。

### 4. 看内核 OOM 记录

```bash
dmesg -T | grep -iE "out of memory|killed process|oom"
journalctl -k --since "1 hour ago" | grep -i oom
```

## 处置方案

| 场景 | 动作 | 风险等级 |
|---|---|---|
| 容器 limit 过小 | 调大 limit + 重启 | L2 |
| 应用内存泄漏 | 临时重启缓解 + 提 issue | L2（重启） |
| 宿主机被非关键进程占满 | 清理/限制该进程 | L2 |
| 正常业务增长导致不足 | 扩容 | L2 |
| 缓存无上限 | 配 maxmemory + 淘汰策略 | L2 |

**注意**：内存问题**没有 L1 自动动作**。重启会丢状态，调 limit 会改配置，
都必须人工确认。平台在这里只做诊断和报告。

## 常见根因归类

1. **容器 limit 小于实际需求** → 启动即 OOM 或运行几分钟后 OOM
2. **JVM 堆未限制**（`-Xmx` 没设）→ JVM 按宿主机内存算，超容器 limit
3. **Go/Rust 应用 RSS 高但正常**（未归还 OS）→ 可调 `GOGC` 或 `MADV_FREE`
4. **缓存无淘汰** → Redis `maxmemory-policy`
5. **连接/请求对象泄漏** → 代码 bug
6. **page cache 占满**（`free` 显示 used 高但 available 正常）→ **不用处理**，
   内核会自动回收。这是最常见的误报。

## 关键判读：available 才是真的

```bash
free -h
#               total        used        free      shared  buff/cache   available
# Mem:           15Gi        12Gi       500Mi       200Mi        2.5Gi       2.0Gi
```

- `used` 高但 `available` 也高 → buff/cache，**正常**
- `available` 低（< 10%）→ 真的不够

Prometheus 对应指标应该用 `node_memory_MemAvailable_bytes`，不是 `MemFree`。
用 `MemFree` 做告警会天天误报。

## 复检判据

```promql
(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100
increase(container_oom_events_total[10m])
```

- 使用率 < 85%
- 10 分钟内无新增 OOM 事件
