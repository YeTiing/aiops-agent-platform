"""LLM 客户端（OpenAI 兼容），带 function calling 与确定性降级。

设计要点：
- 未配置 LLM_API_KEY 时进入 **规则模式**（rule-based fallback），
  保证 dev/test 全链路可跑通、pytest 不依赖外部 API。
- 强制 JSON 输出时用 response_format=json_object，解析失败做一次修复重试。
- 所有调用带超时与重试，失败向上抛 LLMError，由节点决定降级策略。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import settings

log = logging.getLogger(__name__)


class LLMError(Exception):
    pass


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[dict[str, Any]]
    usage: dict[str, int]
    model: str
    fallback: bool = False
    reasoning: str = ""


def llm_available() -> bool:
    return bool(settings.llm_api_key and settings.llm_base_url)


async def chat(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    json_mode: bool = False,
    temperature: float | None = None,
    max_retries: int = 2,
    timeout_cap: float | None = None,
) -> LLMResponse:
    """调用 LLM。

    timeout_cap：单次调用的读超时上限（秒）。用于"必须快返回"的收口调用，
    避免默认 llm_timeout 把工单拖长。
    """
    if not llm_available():
        raise LLMError("LLM 未配置（LLM_API_KEY / LLM_BASE_URL 为空）")

    read_timeout = settings.llm_timeout
    if timeout_cap is not None:
        read_timeout = min(read_timeout, timeout_cap)

    url = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.llm_api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": settings.llm_temperature if temperature is None else temperature,
        "max_tokens": settings.llm_max_tokens,
    }
    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            # 分阶段超时：连接要快失败（网关不通时别等满 60s），
            # 读超时给足（自建网关实测单次 5~15s，长回答更久）。
            timeout = httpx.Timeout(
                connect=min(10.0, read_timeout),
                read=read_timeout,
                write=min(10.0, read_timeout),
                pool=min(10.0, read_timeout),
            )
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code >= 500 and attempt < max_retries:
                raise LLMError(f"上游 {resp.status_code}")
            if resp.status_code != 200:
                raise LLMError(f"LLM 返回 {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            content = msg.get("content") or ""
            # 自建网关常把思维链放在 reasoning_content：
            # 若 content 为空而 reasoning 有内容，说明模型只输出了思考，不能当答案用。
            reasoning = msg.get("reasoning_content") or ""
            if settings.llm_strip_reasoning:
                content = content.strip()
            return LLMResponse(
                content=content,
                tool_calls=msg.get("tool_calls") or [],
                usage=data.get("usage") or {},
                model=data.get("model") or settings.llm_model,
                reasoning=reasoning if not settings.llm_strip_reasoning else "",
            )
        except (httpx.HTTPError, LLMError, KeyError, ValueError) as exc:
            last_exc = exc
            if attempt < max_retries:
                # 指数退避：网关抖动时别立即重打
                await asyncio.sleep(1.0 * (2**attempt))
                continue
    raise LLMError(f"LLM 调用失败: {type(last_exc).__name__}: {last_exc}")


def parse_json_loose(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON。兼容 ```json 包裹、前后有解释文字的情况。"""
    if not text:
        raise LLMError("空响应")
    cleaned = text.strip()

    fence = re.search(r"```(?:json)?\s*(.+?)```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1).strip()

    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 括号配对扫描
    start = cleaned.find("{")
    if start >= 0:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(cleaned)):
            ch = cleaned[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(cleaned[start : i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        break
    raise LLMError(f"无法解析 JSON: {cleaned[:200]}")


async def chat_json(
    messages: list[dict[str, Any]], **kwargs: Any
) -> tuple[dict[str, Any], LLMResponse]:
    resp = await chat(messages, json_mode=True, **kwargs)
    try:
        return parse_json_loose(resp.content), resp
    except LLMError:
        # 一次修复重试
        repair = messages + [
            {"role": "assistant", "content": resp.content},
            {
                "role": "user",
                "content": "上面的输出不是合法 JSON。只输出合法 JSON 对象，不要任何解释或代码块标记。",
            },
        ]
        resp2 = await chat(repair, json_mode=True, **kwargs)
        return parse_json_loose(resp2.content), resp2
