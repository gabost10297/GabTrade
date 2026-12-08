import secrets
from typing import Any

from fastapi import Header, HTTPException, status


def is_valid_token(candidate: Any, expected_token: str) -> bool:
    return isinstance(candidate, str) and secrets.compare_digest(candidate, expected_token)


def make_token_verifier(expected_token: str):
    def verify_token(x_app_token: str | None = Header(default=None)) -> None:
        if not is_valid_token(x_app_token, expected_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )

    return verify_token
