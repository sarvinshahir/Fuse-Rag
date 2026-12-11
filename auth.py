"""Logins: HTTP Basic, one known list of users, passwords from the environment."""
import os
import secrets

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

import settings

security = HTTPBasic()


def password_for(username):
    if username == settings.ADMIN_USER and settings.ADMIN_PASSWORD:
        return settings.ADMIN_PASSWORD
    return os.getenv(f"PASSWORD_{username.upper()}") or settings.SHARED_PASSWORD


def is_admin(username):
    return username == settings.ADMIN_USER and bool(settings.ADMIN_PASSWORD)


def verify_password(credentials: HTTPBasicCredentials = Depends(security)):
    username = credentials.username.lower()
    known = username in settings.USERNAMES
    expected = password_for(username) if known else settings.SHARED_PASSWORD
    correct_password = secrets.compare_digest(
        credentials.password.encode("utf8"),
        expected.encode("utf8")
    )
    if not (known and correct_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return username


def require_admin(username: str = Depends(verify_password)):
    if username != settings.ADMIN_USER:
        raise HTTPException(status_code=403, detail="Access denied")
    if not settings.ADMIN_PASSWORD:
        raise HTTPException(
            status_code=403,
            detail="Admin access is locked until the ADMIN_PASSWORD environment variable is set",
        )
    return username
