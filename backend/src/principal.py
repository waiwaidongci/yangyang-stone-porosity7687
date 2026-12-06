from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.database import pool
from src.enums import Role
from src.errors import Problem
from src.models.users import by_id
from src.security import read_token


bearer = HTTPBearer(auto_error=False)


def current_user(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if credentials is None:
        raise Problem(401, "unauthenticated", "Sign in to continue.")
    try:
        user_id = UUID(read_token(credentials.credentials))
    except (jwt.InvalidTokenError, ValueError):
        raise Problem(401, "invalid_token", "Token is invalid or expired.") from None
    with pool.connection() as conn:
        user = by_id(conn, user_id)
    if user is None:
        raise Problem(401, "account_inactive", "Account is unavailable.")
    return user


def require(role: Role):
    def check(user=Depends(current_user)):
        if user["role"] != role:
            raise Problem(403, "forbidden", f"Action requires role: {role}.")
        return user
    return check


def require_roles(*roles: Role):
    allowed = set(roles)

    def check(user=Depends(current_user)):
        if user["role"] not in allowed:
            wanted = "/".join(role.value for role in roles)
            raise Problem(403, "forbidden", f"Action requires one of roles: {wanted}.")
        return user
    return check
