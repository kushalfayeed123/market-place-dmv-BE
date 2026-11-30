"""Service-key authentication for /internal/* endpoints.

Every internal endpoint requires the ``X-Service-Key`` header to match
``settings.INTERNAL_SERVICE_KEY`` in constant time. The key is never sent to
browsers and these routes are excluded from CORS. When the key is not
configured (local dev without WhatsApp), internal endpoints return 503 so
they can never be accidentally exposed.
"""

import hmac

from app.core.config import settings
from fastapi import HTTPException, Request, status


async def require_service_key(request: Request) -> None:
    """FastAPI dependency: reject requests without a valid X-Service-Key."""
    expected = settings.INTERNAL_SERVICE_KEY
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Internal service endpoints are not configured on this deployment.",
        )
    provided = request.headers.get("X-Service-Key", "")
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid service key",
        )
