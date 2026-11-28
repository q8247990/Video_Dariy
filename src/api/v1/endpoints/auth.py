from typing import Any

from fastapi import APIRouter

from src.api.deps import DB, CurrentUser, Locale
from src.orchestration.auth.use_cases import change_password_use_case, login_use_case
from src.schemas.auth import UserChangePassword, UserLogin
from src.schemas.response import BaseResponse
from src.schemas.user import TokenResponse, UserResponse

router = APIRouter()


@router.post("/login", response_model=BaseResponse[TokenResponse])
def login(db: DB, locale: Locale, data: UserLogin) -> Any:
    result = login_use_case(db, username=data.username, password=data.password, locale=locale)
    if result.code != 0:
        return BaseResponse(code=result.code, message=result.message)

    return BaseResponse(
        data=TokenResponse(
            token=result.token,
            user=UserResponse(id=result.user_id, username=result.username),
        )
    )


@router.post("/change-password", response_model=BaseResponse[dict])
def change_password(
    db: DB, current_user: CurrentUser, locale: Locale, data: UserChangePassword
) -> Any:
    result = change_password_use_case(
        db,
        user=current_user,
        old_password=data.old_password,
        new_password=data.new_password,
        locale=locale,
    )
    if result.code != 0:
        return BaseResponse(code=result.code, message=result.message)

    return BaseResponse(data={"changed": True})
