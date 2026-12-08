# 磁盘打满处置（HostDiskCritical）

## 现象

- 告警 `HostDiskCritical`：磁盘使用率 > 85% 持续 5 分钟。
- 症状链：日志写不进去 → 服务报错 → 容器重启 → 502。
- 这是**最常见的线上事故来源**，且处置有破坏性，必须谨慎。

## 第一步：找出是谁在占空间

```bash
# 1. 整体
df -h

# 2. 逐层下钻（从根开始，按大小排序）
du -xh --max-depth=1 / 2>/dev/null | sort -rh | head -15

# 3. 定位到大文件（>100MB）
find / -xdev -type f -size +100M -exec ls -lh {} \; 2>/dev/null | awk '{print $5, $9}' | sort -rh | head -20

# 4. 已删除但被进程占用的文件（df 满了但 du 对不上）
lsof +L1 2>/dev/null | awk '{print $1, $2, $7, $9}' | sort -k3 -rn | head -20
```

### 关键判读：df 和 du 对不上

如果 `df` 显示 95% 但 `du` 加起来只有 40%，说明有**已删除但仍被进程持有**的文件。
这种情况删文件没用，必须重启持有该文件的进程，或：

```bash
# 找到持有已删除文件的进程
lsof +L1 | grep deleted
# 清空该文件描述符（不重启进程）
: > /proc/<PID>/fd/<FD>
```

## 第二步：判断哪些能删

| 类型 | 能删吗 | 说明 |
|---|---|---|
| 应用日志 `*.log`（>30 天） | ✅ 可归档 | 移到隔离区，可回滚 |
| `journalctl` 日志 | ✅ 可 vacuum | `journalctl --vacuum-time=7d` |
| Docker 容器日志 | ✅ 可 truncate | 见下方 |
| Docker 悬空镜像/停止容器 | ✅ 可清理 | 但要确认不是别人在用的 |
| 数据库 WAL/binlog | ⚠️ 需评估 | 删了可能破坏复制 |
| 备份文件 | ⚠️ 需确认 | 可能是唯一副本 |
| 数据库数据文件 | ❌ 禁止 | |

## 第三步：安全清理

### Docker 日志（最常见）

```bash
# 查看各容器日志大小
du -sh /var/lib/docker/containers/*/*-json.log 2>/dev/null | sort -rh | head -10

# 清空单个容器日志（不删文件，避免 inode 变化）
truncate -s 0 /var/lib/docker/containers/<ID>/<ID>-json.log
```

永久方案：在 daemon.json 配 log rotation。

```json
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "20m", "max-file": "3" }
}
```

### systemd journal

```bash
journalctl --disk-usage
journalctl --vacuum-time=7d
journalctl --vacuum-size=500M
```

### 应用归档日志（平台的 L1 动作）

平台执行的是 **隔离** 而非删除：

```bash
# 实际执行效果（destructive 但可回滚）
mv /var/log/app/*.log.2025-* /var/log/app/.aiops_quarantine/<ts>/
```

回滚就是从隔离区搬回。

## 第四步：复检

```promql
(1 - node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}) * 100
```

降到 85% 以下算通过。未降下来 → 平台的自动回滚会把隔离的文件搬回，
并升级为人工告警（说明清理的量不够，或空间被别的东西占着）。

## 常见根因归类

1. **应用日志无轮转** → 配 logrotate / 容器 log-opts
2. **Docker 日志无上限** → daemon.json
3. **journal 无限制** → `Storage=volatile` 或 vacuum
4. **数据库 binlog/WAL 堆积** → 配保留策略
5. **临时文件未清理** → `/tmp` 定时清
6. **核心转储（core dump）** → `/var/lib/systemd/coredump`
7. **已删除文件被进程持有** → 清 `/proc/<pid>/fd/`

## 安全边界（重要）

平台只自动清理满足全部条件的文件：
- 路径在 `AIOPS_LOG_PURGE_ROOT` 白名单目录下
- 修改时间超过 N 天（默认 30）
- 是普通文件（不动目录、不动符号链接）
- 单次最多 N 个（默认 50）

任何不满足的路径一律拒绝并转人工。
