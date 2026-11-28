"""Credential checks, token minting and the password-change rule.

The auth routes used to verify password hashes and sign JWTs inline. Those are
security-critical business rules, so they live here, wrapping the
:mod:`src.core.security` helpers (which stay the single implementation for
hashing and signing). The endpoints only map a result onto the ``BaseResponse``
envelope; the wire contract (HTTP 401 + business ``4011`` as the frontend's
logout trigger, token format and claims untouched) does not change.

Commit ownership mirrors the legacy routes: a successful login stamps
``last_login_at`` and commits **before** the token is minted; a failed login
writes nothing. A successful password change commits; a wrong old password
never touches the stored hash.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Final

from sqlalchemy.orm import Session

from src.core.i18n import t
from src.core.security import create_access_token, get_password_hash, verify_password
from src.models.admin_user import AdminUser

#: Business codes mirrored as literals (the transport ``BusinessCode`` enum
#: must not be imported from orchestration): ``VALIDATION_ERROR`` /
#: ``UNAUTHORIZED``.
OK: Final = 0
VALIDATION_ERROR: Final = 4000
UNAUTHORIZED: Final = 4011


@dataclass(frozen=True)
class LoginResult:
    """Outcome of a login attempt.

    On failure ``code`` is ``4011`` with the localized
    ``auth.invalid_credentials`` message and the payload fields stay empty.
    """

    code: int
    message: str = ""
    token: str = ""
    user_id: int = 0
    username: str = ""


@dataclass(frozen=True)
class ChangePasswordResult:
    """Outcome of a password change (``4000`` when the old password is wrong)."""

    code: int
    message: str = ""


def load_admin_user(db: Session, user_id: int) -> AdminUser | None:
    """Fetch an admin account by primary key (``None`` when absent).

    Single source for the bearer-token user lookup behind the HTTP auth
    dependency :func:`src.api.deps.get_current_user`. The transport keeps the
    JWT decode and the 401 mapping; the Session read itself must not live in
    ``src/api`` (architecture gate ``api_no_orm_writes``, whole-tree fail-closed
    since Todo 52). Semantics are the verbatim legacy query: first row whose
    ``AdminUser.id`` matches, no eager options, no commit.
    """

    return db.query(AdminUser).filter(AdminUser.id == user_id).first()


def login_use_case(
    db: Session,
    *,
    username: str,
    password: str,
    locale: str,
) -> LoginResult:
    """Authenticate by username/password and mint the access token.

    Unknown usernames and wrong passwords answer identically (same code and
    message) so the endpoint cannot be used to enumerate accounts.
    """

    user = db.query(AdminUser).filter(AdminUser.username == username).first()
    if not user or not verify_password(password, user.password_hash):
        return LoginResult(code=UNAUTHORIZED, message=t("auth.invalid_credentials", locale))

    user.last_login_at = datetime.now(timezone.utc)
    db.commit()

    token = create_access_token(subject=str(user.id))
    return LoginResult(code=OK, token=token, user_id=user.id, username=user.username)


def change_password_use_case(
    db: Session,
    *,
    user: AdminUser,
    old_password: str,
    new_password: str,
    locale: str,
) -> ChangePasswordResult:
    """Re-hash and persist ``new_password`` after verifying the old one.

    The minimum-length rule itself stays in the transport schema
    (``UserChangePassword``, 422 on short values); this use case only owns the
    credential verification and the write.
    """

    if not verify_password(old_password, user.password_hash):
        return ChangePasswordResult(
            code=VALIDATION_ERROR, message=t("auth.incorrect_old_password", locale)
        )

    user.password_hash = get_password_hash(new_password)
    db.commit()
    return ChangePasswordResult(code=OK)


__all__ = [
    "ChangePasswordResult",
    "LoginResult",
    "change_password_use_case",
    "login_use_case",
]
