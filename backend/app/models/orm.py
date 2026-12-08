"""ORM 模型：与 deploy/postgres/init.sql 保持一致。

SQLite（dev）下 pgvector / JSONB / TSVECTOR 会退化为通用类型，
因此这里用方言无关的类型声明，向量列只在 PG 分支启用。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from app.config import settings


class Base(DeclarativeBase):
    pass


class JSONType(TypeDecorator):
    """JSONB（PG）/ JSON（SQLite）统一。""

    实现注意：SQLAlchemy 的 JSON 在 SQLite 下已能存 dict，直接透传即可。
    """

    impl = JSON
    cache_ok = True


def _uuid() -> str:
    return uuid.uuid4().hex


class JsonList(TypeDecorator):
    """字符串列表：PG 用 text[]，SQLite 用 JSON。

    为什么需要：init.sql 里 tags / error_codes 定义为 text[]（便于 GIN 索引与
    `&&` 数组匹配），而 ORM 若统一声明为 JSON，在 PostgreSQL 下会报
    "column is of type text[] but expression is of type json"。
    """

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import ARRAY
            from sqlalchemy import String

            return dialect.type_descriptor(ARRAY(String()))
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value, dialect):
        if value is None:
            return [] if dialect.name == "postgresql" else []
        return list(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return []
        return list(value)


class VectorType(TypeDecorator):
    """向量列：PG 用 pgvector，SQLite 用 JSON 文本。

    init.sql 里 embedding 是 vector(1024) 并建了 HNSW 索引；若 ORM 声明成 JSON，
    PostgreSQL 会报 "column embedding is of type vector but expression is of type json"。
    dev（SQLite）没有 pgvector，退化为 JSON 存 float 列表，检索走进程内余弦。
    """

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            try:
                from pgvector.sqlalchemy import Vector

                return dialect.type_descriptor(Vector(settings.embedding_dim))
            except ImportError:
                # pgvector-python 未安装时退回 JSON（生产会明显变慢，但不崩）
                return dialect.type_descriptor(JSON())
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if dialect.name == "postgresql":
            # asyncpg 需要 list[float]；pgvector.sa 会做适配
            return list(value)
        return list(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return list(value)


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="alert")
    title: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="warning")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running", index=True)
    intent: Mapped[str | None] = mapped_column(String(16), nullable=True)
    alert_payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    root_cause: Mapped[str | None] = mapped_column(Text, nullable=True)
    remediation_plan: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    risk_level: Mapped[str | None] = mapped_column(String(4), nullable=True)
    report_md: Mapped[str | None] = mapped_column(Text, nullable=True)
    kb_exported: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    audits: Mapped[list["ToolAuditLog"]] = relationship(
        back_populates="incident", cascade="all, delete-orphan", order_by="ToolAuditLog.id"
    )
    actions: Mapped[list["RemediationAction"]] = relationship(
        back_populates="incident", cascade="all, delete-orphan", order_by="RemediationAction.id"
    )


class ToolAuditLog(Base):
    __tablename__ = "tool_audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("incidents.id", ondelete="CASCADE"), index=True
    )
    step_no: Mapped[int] = mapped_column(Integer, default=0)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    risk_level: Mapped[str] = mapped_column(String(4), default="L0")
    args_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    incident: Mapped[Incident] = relationship(back_populates="audits")


class RemediationAction(Base):
    __tablename__ = "remediation_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("incidents.id", ondelete="CASCADE"), index=True
    )
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    risk_level: Mapped[str] = mapped_column(String(4), nullable=False)
    before_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    approval_status: Mapped[str] = mapped_column(String(16), default="auto")
    approver: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verify_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    verify_detail: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    rolled_back: Mapped[bool] = mapped_column(Boolean, default=False)
    rollback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rollback_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    executed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    incident: Mapped[Incident] = relationship(back_populates="actions")


class RagDocument(Base):
    __tablename__ = "rag_documents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source_path: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    category: Mapped[str] = mapped_column(String(48), default="general")
    service: Mapped[str | None] = mapped_column(String(48), nullable=True)
    tags: Mapped[list[str]] = mapped_column(JsonList, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    content_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    chunks: Mapped[list["RagChunk"]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )


class RagChunk(Base):
    __tablename__ = "rag_chunks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("rag_documents.id", ondelete="CASCADE"), index=True
    )
    heading_path: Mapped[str] = mapped_column(Text, default="")
    ordinal: Mapped[int] = mapped_column(Integer, default=0)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    error_codes: Mapped[list[str]] = mapped_column(JsonList, default=list)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    token_len: Mapped[int] = mapped_column(Integer, default=0)
    # 向量列：prod 用 pgvector（init.sql 里已建 vector(1024) + HNSW），
    # dev 用 JSON 文本存，检索走 rag/retriever.py 的内存余弦。
    embedding: Mapped[list[float] | None] = mapped_column(VectorType, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    document: Mapped[RagDocument] = relationship(back_populates="chunks")


class KbExportJob(Base):
    __tablename__ = "kb_export_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("incidents.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(16), default="pending")
    doc_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Approver(Base):
    __tablename__ = "approvers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    principal: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(16), default="operator")
    can_approve_l2: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


Index("ix_audit_incident_id", ToolAuditLog.incident_id, ToolAuditLog.id)
Index("ix_remediation_incident", RemediationAction.incident_id, RemediationAction.id)
