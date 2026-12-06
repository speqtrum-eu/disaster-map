"""Static API-key auth for sensitive REST endpoints.

A single shared secret checked via the `X-API-Key` header -- enough to keep
state-changing endpoints (currently just POST /streams) from being open to
anyone who can reach the port, not a full identity/authz system. There's no
per-user key, rotation, or scoping here; if that's ever needed this should
be replaced, not extended.

Deliberately NOT applied to /viewer: NiceGUI's session model doesn't mesh
with a header-based key (see docs/architecture.md for the known gap), and
reworking that is out of scope here.
"""

from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, status

from src.utils.config import settings


async def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    # constant-time comparison -- this is a shared secret, not public data.
    if x_api_key is None or not hmac.compare_digest(x_api_key, settings.api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="missing or invalid API key"
        )
