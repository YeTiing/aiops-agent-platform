"""Markdown 结构化切片：按标题层级切 + 保留元数据。

对应文档 7 节：
- 按 Markdown 标题层级切片，避免把完整的排查命令截断
- 保留元数据（service、error_code、category）
- 从正文抽出错误码（401/429/524…）用于精准匹配
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

# 错误码：HTTP 状态码、内核/运行时错误串
HTTP_CODE_RE = re.compile(r"\b(4\d{2}|5\d{2})\b")
KNOWN_ERROR_CODES = {
    "401", "402", "403", "404", "408", "413", "422", "429",
    "500", "502", "503", "504", "524", "529",
}
TEXT_ERROR_PATTERNS = [
    "context deadline exceeded",
    "connection refused",
    "connection reset",
    "no such host",
    "i/o timeout",
    "EOF",
    "OOMKilled",
    "timeout",
    "TIMEWAIT",
    "TIME_WAIT",
    "too many open files",
    "no space left on device",
    "TLS handshake timeout",
    "broken pipe",
]

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


@dataclass
class Chunk:
    content: str
    heading_path: str
    ordinal: int
    error_codes: list[str] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)
    token_len: int = 0

    @property
    def id(self) -> str:
        raw = f"{self.heading_path}|{self.ordinal}|{self.content[:200]}"
        return "chunk_" + hashlib.sha1(raw.encode()).hexdigest()[:24]


def _extract_codes(text: str) -> list[str]:
    codes: set[str] = set()
    for m in HTTP_CODE_RE.finditer(text):
        if m.group(1) in KNOWN_ERROR_CODES:
            codes.add(m.group(1))
    low = text.lower()
    for pat in TEXT_ERROR_PATTERNS:
        if pat.lower() in low:
            codes.add(pat)
    return sorted(codes)


def _estimate_tokens(text: str) -> int:
    """粗估：中文按字、英文按 4 字符 1 token。"""
    cn = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cn
    return cn + max(1, other // 4)


def chunk_markdown(
    raw: str,
    *,
    max_chars: int = 1200,
    min_chars: int = 80,
    doc_meta: dict[str, str] | None = None,
) -> list[Chunk]:
    """按标题层级切片。

    策略：
    1. 以 h1..h6 为界把文档分节，维护 heading 栈；
    2. 单节超过 max_chars 时按段落（空行）继续切，句末不硬断代码块；
    3. 代码块内部不切（三反引号配对保护）；
    4. 过短的节并入上一节（避免产生大量无信息碎片）。
    """
    doc_meta = doc_meta or {}
    lines = raw.splitlines()

    sections: list[tuple[str, list[str]]] = []
    stack: list[tuple[int, str]] = []
    buf: list[str] = []
    in_fence = False

    def flush() -> None:
        nonlocal buf
        if buf:
            path = " / ".join(t for _, t in stack)
            sections.append((path, buf))
            buf = []

    for line in lines:
        if line.strip().startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        if in_fence:
            buf.append(line)
            continue

        m = HEADING_RE.match(line)
        if m:
            flush()
            level = len(m.group(1))
            title = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            buf.append(line)  # 标题本身留在段首，检索时更可读
            continue
        buf.append(line)
    flush()

    chunks: list[Chunk] = []
    ordinal = 0
    for path, body_lines in sections:
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        pieces = _split_long(body, max_chars)
        if len(pieces) == 1 and len(pieces[0]) < min_chars and chunks:
            # 过短碎片并入上一块
            prev = chunks[-1]
            prev.content = prev.content + "\n\n" + pieces[0]
            prev.token_len = _estimate_tokens(prev.content)
            prev.error_codes = sorted(set(prev.error_codes) | set(_extract_codes(pieces[0])))
            continue
        for piece in pieces:
            chunks.append(
                Chunk(
                    content=piece,
                    heading_path=path,
                    ordinal=ordinal,
                    error_codes=_extract_codes(piece),
                    meta=dict(doc_meta),
                    token_len=_estimate_tokens(piece),
                )
            )
            ordinal += 1
    return chunks


def _split_long(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]

    parts: list[str] = []
    cur: list[str] = []
    cur_len = 0
    in_fence = False

    for para in text.split("\n\n"):
        para_len = len(para)
        # 代码块不拆：即使超长也整体成块
        if para.strip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and cur_len + para_len > max_chars and cur:
            parts.append("\n\n".join(cur).strip())
            cur, cur_len = [], 0
        cur.append(para)
        cur_len += para_len + 2

    if cur:
        parts.append("\n\n".join(cur).strip())
    return [p for p in parts if p]


def chunk_file(path: str, raw: str, *, max_chars: int = 1200) -> list[Chunk]:
    """按文件路径推断 category / service 元数据。"""
    norm = path.replace("\\", "/").lower()
    category = "general"
    service = ""
    if "newapi_sop" in norm:
        category, service = "newapi_sop", "new-api"
    elif "linux_network" in norm:
        category, service = "linux_network", "host"
    elif "postmortem" in norm:
        category, service = "postmortem", "postmortem"
    return chunk_markdown(
        raw,
        max_chars=max_chars,
        doc_meta={"category": category, "service": service, "path": path},
    )
