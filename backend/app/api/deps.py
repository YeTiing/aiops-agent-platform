"""API 鉴权（ANALYSIS A4）。

- 所有 /api/v1/** 需要 Bearer token 或 X-AIOps-Token。
- 审批接口身份只从 token 映射取，不读 body 里的 approver。
- dev 可 AIOPS_AUTH_DISABLED=true 关闭（仅本地）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status

from app.config import settings

log = logging.getLogger(__name__)


@dataclass
class Principal:
    name: str
    role: str
    can_approve_l2: bool


# 生产可换成 DB 表 approvers 查询；这里给最小实现 + 环境变量扩展
_ENV_PRINCIPALS = {
    # token 值由 AIOPS_API_TOKEN 指定，对应 admin 身份
    "admin": Principal(name="console:admin", role="admin", can_approve_l2=True),
    "operator": Principal(name="console:operator", role="operator", can_approve_l2=False),
}


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    token = request.headers.get("x-aiops-token")
    return token.strip() if token else None


async def require_auth(request: Request) -> Principal:
    if settings.auth_disabled and not settings.is_prod:
        return _ENV_PRINCIPALS["admin"]

    token = _extract_token(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少访问令牌",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 常量时间比较，避免时序侧信道
    import hmac

    if not hmac.compare_digest(token, settings.api_token):
        log.warning("auth failed from %s", request.client.host if request.client else "?")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="令牌无效")

    return _ENV_PRINCIPALS["admin"]


async def require_approver(principal: Principal = Depends(require_auth)) -> Principal:
    if not principal.can_approve_l2:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="该账号无 L2 审批权限"
        )
    return principal


AuthDep = Depends(require_auth)
ApproverDep = Depends(require_approver)
