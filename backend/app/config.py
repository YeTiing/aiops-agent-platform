"""Pydantic Settings：所有可调参数集中在这里，代码里不出现魔法数字。"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── 运行环境 ──
    aiops_env: Literal["dev", "prod", "test"] = Field(default="dev", alias="AIOPS_ENV")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    tz: str = Field(default="Asia/Shanghai", alias="TZ")

    # ── 接入鉴权 ──
    api_token: str = Field(default="dev-token-change-me", alias="AIOPS_API_TOKEN")
    lark_sign_secret: str = Field(default="", alias="LARK_SIGN_SECRET")
    auth_disabled: bool = Field(default=False, alias="AIOPS_AUTH_DISABLED")

    # ── 执行模式与熔断（ANALYSIS 4.4） ──
    execute_mode: Literal["plan", "execute"] = Field(default="plan", alias="AIOPS_EXECUTE_MODE")
    kill_switch: bool = Field(default=False, alias="AIOPS_KILL_SWITCH")

    # ── 存储 ──
    postgres_dsn: str = Field(
        default="postgresql+asyncpg://aiops:aiops_dev_pw@localhost:5432/aiops",
        alias="POSTGRES_DSN",
    )
    redis_url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL")
    sqlite_path: str = Field(default="data/aiops_dev.db", alias="SQLITE_PATH")

    # ── 外部系统 ──
    prometheus_url: str = Field(default="http://localhost:9090", alias="PROMETHEUS_URL")
    prometheus_timeout: float = Field(default=10.0, alias="PROMETHEUS_TIMEOUT")
    grafana_url: str = Field(default="http://localhost:3000", alias="GRAFANA_URL")
    lark_webhook: str = Field(default="", alias="LARK_WEBHOOK")
    wecom_webhook: str = Field(default="", alias="WECOM_WEBHOOK")

    # ── New API 业务侧 ──
    newapi_db_url: str = Field(default="", alias="NEWAPI_DB_URL")
    newapi_api_base: str = Field(default="", alias="NEWAPI_API_BASE")
    newapi_admin_token: str = Field(default="", alias="NEWAPI_ADMIN_TOKEN")
    newapi_container: str = Field(default="new-api", alias="NEWAPI_CONTAINER")
    newapi_query_timeout: float = Field(default=8.0, alias="NEWAPI_QUERY_TIMEOUT")
    # 渠道写操作通道：api（默认，走管理接口，库可只读）/ db（需写权限）
    newapi_write_mode: str = Field(default="api", alias="NEWAPI_WRITE_MODE")

    # ── LLM ──
    llm_base_url: str = Field(default="https://api.openai.com/v1", alias="LLM_BASE_URL")
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_model: str = Field(default="gpt-4o-mini", alias="LLM_MODEL")
    llm_temperature: float = Field(default=0.1, alias="LLM_TEMPERATURE")
    llm_timeout: float = Field(default=60.0, alias="LLM_TIMEOUT")
    llm_max_tokens: int = Field(default=2000, alias="LLM_MAX_TOKENS")
    # 连续失败多少次才降级到规则模式。
    # 自建网关（如 3050）单次 chat 实测 5~15s，偶发更久；一次超时不该
    # 直接把排障降级成模板拼接，所以给容错次数并做退避重试。
    llm_max_consecutive_failures: int = Field(
        default=3, alias="LLM_MAX_CONSECUTIVE_FAILURES"
    )
    # 自建网关（如 command-code proxy）支持 reasoning_content 分离输出；
    # 置 true 时只取 content，忽略思维链，避免污染 JSON 解析。
    llm_strip_reasoning: bool = Field(default=True, alias="LLM_STRIP_REASONING")

    # ── Embedding / Rerank ──
    embedding_base_url: str = Field(default="", alias="EMBEDDING_BASE_URL")
    embedding_api_key: str = Field(default="", alias="EMBEDDING_API_KEY")
    embedding_model: str = Field(default="bge-m3", alias="EMBEDDING_MODEL")
    embedding_dim: int = Field(default=1024, alias="EMBEDDING_DIM")
    # 部分模型（如阿里 text-embedding-v4/v3）支持用请求参数指定输出维度，
    # 而另一些（如 bge-m3、qwen3.7-embedding）维度固定、传了会报错。
    # 置 true 时把 EMBEDDING_DIM 作为 dimensions 传入请求体。
    embedding_send_dimensions: bool = Field(default=False, alias="EMBEDDING_SEND_DIMENSIONS")
    # 阿里云百炼单次最多 10 条，超了直接 400，必须分片
    embedding_batch: int = Field(default=10, alias="EMBEDDING_BATCH")
    embedding_timeout: float = Field(default=60.0, alias="EMBEDDING_TIMEOUT")
    rerank_base_url: str = Field(default="", alias="RERANK_BASE_URL")
    rerank_api_key: str = Field(default="", alias="RERANK_API_KEY")
    rerank_model: str = Field(default="bge-reranker-v2-m3", alias="RERANK_MODEL")

    # ── 告警防风暴 ──
    alert_dedup_ttl: int = Field(default=300, alias="ALERT_DEDUP_TTL")
    remediate_cooldown_ttl: int = Field(default=1800, alias="REMEDIATE_COOLDOWN_TTL")

    # ── 策略与熔断参数（ANALYSIS 三） ──
    tool_timeout: float = Field(default=10.0, alias="TOOL_TIMEOUT")
    max_tool_calls: int = Field(default=8, alias="MAX_TOOL_CALLS")
    recursion_limit: int = Field(default=20, alias="GRAPH_RECURSION_LIMIT")
    log_tail_lines: int = Field(default=50, alias="LOG_TAIL_LINES")
    log_max_bytes: int = Field(default=8192, alias="LOG_MAX_BYTES")
    verify_wait_seconds: int = Field(default=45, alias="VERIFY_WAIT_SECONDS")
    verify_worsen_ratio: float = Field(default=0.2, alias="VERIFY_WORSEN_RATIO")
    approval_timeout_minutes: int = Field(default=15, alias="APPROVAL_TIMEOUT_MINUTES")

    # ── RAG ──
    rag_top_k: int = Field(default=5, alias="RAG_TOP_K")
    rag_rrf_k: int = Field(default=60, alias="RAG_RRF_K")
    rag_reject_score: float = Field(default=0.35, alias="RAG_REJECT_SCORE")
    # 语义强命中下限：原始余弦 ≥ 该值即可视为有效证据，不受保守的 rerank 分否决
    rag_semantic_floor: float = Field(default=0.40, alias="RAG_SEMANTIC_FLOOR")
    rag_chunk_max_chars: int = Field(default=1200, alias="RAG_CHUNK_MAX_CHARS")
    rag_candidate_pool: int = Field(default=40, alias="RAG_CANDIDATE_POOL")

    # ── 知识库路径 ──
    knowledge_dir: str = Field(default="knowledge", alias="KNOWLEDGE_DIR")

    @field_validator("prometheus_url", "grafana_url", "llm_base_url", mode="after")
    @classmethod
    def _strip_slash(cls, v: str) -> str:
        return v.rstrip("/") if v else v

    @property
    def is_prod(self) -> bool:
        return self.aiops_env == "prod"

    @property
    def is_dev(self) -> bool:
        return self.aiops_env in ("dev", "test")

    @property
    def use_sqlite(self) -> bool:
        """dev/test 用 SQLite，无需 Docker 即可跑通全链路。"""
        return self.is_dev

    @property
    def dsn(self) -> str:
        if self.use_sqlite:
            path = self.sqlite_path
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            return f"sqlite+aiosqlite:///{path}"
        return self.postgres_dsn

    @property
    def execution_allowed(self) -> bool:
        """L1/L2 动作是否允许真正执行（plan 模式 / kill switch 都拦截）。"""
        return self.execute_mode == "execute" and not self.kill_switch


    @property
    def knowledge_path(self) -> str:
        """知识库绝对路径。

        坑：.env 里写 `KNOWLEDGE_DIR=knowledge` 时，相对路径会按**当前工作目录**解析。
        从 backend/ 启动就变成 backend/knowledge（不存在），扫描结果为 0 且不报错，
        表现为"检索总说无命中"，极难定位。
        这里统一解析：相对路径优先按仓库根解析，其次按 cwd。
        """
        raw = self.knowledge_dir
        p = Path(raw)
        if p.is_absolute():
            return str(p)

        # backend/app/config.py -> backend/app -> backend -> 仓库根
        repo_root = Path(__file__).resolve().parents[2]
        candidates = [
            repo_root / raw,          # <repo>/knowledge   ← 期望
            Path.cwd() / raw,         # <cwd>/knowledge
            Path.cwd().parent / raw,  # 从 backend/ 启动时
        ]
        for c in candidates:
            if c.is_dir():
                return str(c.resolve())
        # 都不存在时返回仓库根下的路径，让上层能打印出"期望位置"
        return str((repo_root / raw).resolve())

    @property
    def knowledge_path_exists(self) -> bool:
        return Path(self.knowledge_path).is_dir()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]


settings = get_settings()
