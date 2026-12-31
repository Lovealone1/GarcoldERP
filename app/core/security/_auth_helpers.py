from typing import Optional, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_rules import Rule
from app.core.security.deps import auth_deps
from app.v1_0.services import AuthService

async def require_claims(authorization: Optional[str]) -> Dict[str, Any]:
    if not authorization:
        raise Rule.AUTH_REQUIRED.error(401, "missing Authorization")
    if not authorization.startswith("Bearer "):
        raise Rule.AUTH_SCHEME.error(401, "invalid auth scheme")
    try:
        return await auth_deps.claims(authorization)
    except ValueError:
        raise Rule.AUTH_INVALID.error(status_code=401)


async def ensure_current_user(
    db: AsyncSession,
    authorization: Optional[str],
    auth_service: AuthService,
):
    claims = await require_claims(authorization)
    sub = claims.get("sub")
    if not sub:
        raise Rule.AUTH_SUBJECT.error(status_code=401, detail="sub faltante")

    email = claims.get("email")
    name = None
    umd = claims.get("user_metadata")
    if isinstance(umd, dict):
        name = umd.get("full_name") or umd.get("name")

    return await auth_service.ensure_user(
        db, sub=sub, email=email, display_name=name
    )
