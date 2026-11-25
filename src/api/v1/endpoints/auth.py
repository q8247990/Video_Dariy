from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter

from src.api.deps import DB, CurrentUser, Locale
from src.api.error_status import BusinessCode
from src.core.i18n import t
from src.core.security import create_access_token, get_password_hash, verify_password
from src.models.admin_user import AdminUser
from src.schemas.auth import UserChangePassword, UserLogin
from src.schemas.response import BaseResponse
from src.schemas.user import TokenResponse, UserResponse

router = APIRouter()


@router.post("/login", response_model=BaseResponse[TokenResponse])
def login(db: DB, locale: Locale, data: UserLogin) -> Any:
    user = db.query(AdminUser).filter(AdminUser.username == data.username).first()
    if not user or not verify_password(data.password, user.password_hash):
        return BaseResponse(
            code=BusinessCode.UNAUTHORIZED, message=t("auth.invalid_credentials", locale)
        )

    user.last_login_at = datetime.now(timezone.utc)
    db.commit()

    token = create_access_token(subject=str(user.id))
    return BaseResponse(
        data=TokenResponse(token=token, user=UserResponse(id=user.id, username=user.username))
    )


@router.post("/change-password", response_model=BaseResponse[dict])
def change_password(
    db: DB, current_user: CurrentUser, locale: Locale, data: UserChangePassword
) -> Any:
    if not verify_password(data.old_password, current_user.password_hash):
        return BaseResponse(
            code=BusinessCode.VALIDATION_ERROR, message=t("auth.incorrect_old_password", locale)
        )

    current_user.password_hash = get_password_hash(data.new_password)
    db.commit()
    return BaseResponse(data={"changed": True})
