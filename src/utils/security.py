"""
Security helpers.

- Simple Bearer token enforcement for admin routes
- If no API token is configured, only requests from this machine are accepted.
  These routes install packages, clone repositories and change the catalog, so
  a server that was started without a token must not offer them to everyone.
  ALLOW_ANONYMOUS_ADMIN=true restores open access for local development.

Usage in routes:

    from fastapi import Depends, APIRouter
    from ..utils.security import require_api_token

    router = APIRouter()

    @router.post("/catalog/ingest", dependencies=[Depends(require_api_token)])
    def ingest(...): ...
"""

from __future__ import annotations


import hmac
import ipaddress

from fastapi import HTTPException, Request, status

from ..config import settings


def is_auth_enabled() -> bool:
    return bool(settings.API_TOKEN)


def _is_loopback(request: Request) -> bool:
    # A proxy on this machine forwards other people's requests: not local.
    if any(h in request.headers for h in ("x-forwarded-for", "forwarded", "cf-connecting-ip")):
        return False
    try:
        return ipaddress.ip_address(request.client.host).is_loopback
    except (AttributeError, ValueError):
        return False


def require_api_token(request: Request) -> None:
    """
    FastAPI dependency: enforce simple Bearer token auth if configured.

    Accepts:
      - Authorization: Bearer <token>
      - or query parameter ?token=<token> (useful for local testing)
    """
    if not is_auth_enabled():
        request.state.is_admin = False
        if settings.ALLOW_ANONYMOUS_ADMIN or _is_loopback(request):
            return
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This endpoint is disabled: the server has no API_TOKEN configured.",
        )

    auth = request.headers.get("Authorization") or request.headers.get("authorization") or ""
    token = None

    if auth.lower().startswith("bearer "):
        token = auth.split(None, 1)[1].strip()
    elif "token" in request.query_params:
        token = request.query_params.get("token")

    if not token or not hmac.compare_digest(token.encode(), settings.API_TOKEN.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.is_admin = True
