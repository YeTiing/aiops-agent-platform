# AIOps 平台 — Docker 隔离说明（重要）

本机上**同时有另一个 AI 在跑另一个项目**，两边都用 Docker。为杜绝互相干扰，
本项目的 Docker 资源全部独占一套命名空间。**任何时候都不要改动下列标识**，
改成默认值（`aiops-postgres` / 5432 / 9090 …）就会和对方撞车。

## 1. 命名空间对照表

| 资源 | 本项目（Zephyr） | 说明 |
|---|---|---|
| Compose 项目名 | `zephyr-aiops` | 由 `docker-compose.yml` 的 `name:` 固定；`COMPOSE_PROJECT_NAME` 也指向它 |
| 网络 | `zephyr-aiops-net` | 独立 bridge 网络，不共享 |
| 卷 | `zephyr-aiops-pgdata` / `-redisdata` / `-promdata` / `-amdata` / `-grafanadata` | 显式命名，避免被 compose 默认前缀吞掉 |
| 容器前缀 | `zephyr-aiops-*` | 每个 `container_name` 都带前缀 |

## 2. 端口分配（1xxxx 段，与对方默认端口完全错开）

| 服务 | 本项目端口 | 对方/系统默认端口（避免） |
|---|---|---|
| PostgreSQL | **15432** | 5432 |
| Redis | **16379** | 6379 |
| Prometheus | **19090** | 9090 |
| Alertmanager | **19093** | 9093 |
| Blackbox | **19115** | 9115 |
| Grafana | **13000** | 3000 |
| Backend (FastAPI) | **18000** | 8000 |
| Frontend | **18080** | 8080 |
| node-exporter | **19100** | 9100 |
| cAdvisor | **18081** | 8080 |
| newapi-exporter | **19101** | 9101 |

全部可在 `.env` 覆盖；改端口时**只改本项目 `.env`**，不要去动对方进程。

## 3. 冲突自查（一条命令）

```powershell
cd D:\22ndCentury\aiops-agent-platform
pwsh scripts\check-isolation.ps1
```

脚本会：
- 列出所有 `zephyr-aiops-*` 容器 / 卷 / 网络（只认这些）
- 检查 1xxxx 端口是否被别的进程占用
- 如果发现某端口被**非本项目**进程占用，直接报出来，不自动 kill（避免误杀对方）

## 4. 操作纪律

- 只对 `zephyr-aiops` 这个 compose 项目做 `up/down/logs/ps`：
  `docker compose -p zephyr-aiops ...`
- **绝不执行** `docker system prune` / `docker volume prune` / `docker rm -f $(docker ps -aq)`
  —— 那会把对方的容器一起清掉。
- 停本项目一律 `docker compose -p zephyr-aiops down`（不加 `-v` 保数据；要清数据先确认）。
- 看日志加前缀过滤：`docker logs zephyr-aiops-backend`。

## 5. 本机 dev 模式（不碰 Docker）

后端在 `AIOPS_ENV=dev` 下用 SQLite + 内存 KV + 内存向量库，跑 pytest 和本地起服务
都不需要 Docker，也就不会和对方抢资源：

```powershell
cd backend
python -m pytest -q
python -m uvicorn app.main:app --port 18000 --reload
```
