import time
from dataclasses import dataclass

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import config

bearer = HTTPBearer()


@dataclass
class User:
    id: str
    role: str


def issue(user_id: str, role: str) -> str:
    return jwt.encode({"sub": user_id, "role": role, "exp": int(time.time()) + 3600}, config.JWT_SECRET, "HS256")


def current(credentials: HTTPAuthorizationCredentials = Depends(bearer)) -> User:
    try:
        claims = jwt.decode(credentials.credentials, config.JWT_SECRET, algorithms=["HS256"],
                            options={"require": ["exp", "sub", "role"]})
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "invalid token") from exc
    return User(claims["sub"], claims["role"])


def require(role: str):
    def check(user: User = Depends(current)) -> User:
        if user.role != role:
            raise HTTPException(403, f"{role} role required")
        return user
    return check
