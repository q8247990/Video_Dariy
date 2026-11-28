from typing import Any

from fastapi import APIRouter

from src.api.deps import DB, CurrentUser
from src.api.error_status import BusinessCode
from src.schemas.response import BaseResponse
from src.schemas.system_config import SystemConfigUpdate
from src.services.system_config_registry import (
    SystemConfigValidationError,
    apply_updates,
    masked_configs,
)

router = APIRouter()


@router.get("", response_model=BaseResponse[dict])
def get_system_config(db: DB, current_user: CurrentUser) -> Any:
    return BaseResponse(data=masked_configs(db))


@router.put("", response_model=BaseResponse[dict])
def update_system_config(db: DB, current_user: CurrentUser, data: SystemConfigUpdate) -> Any:
    try:
        apply_updates(db, data.model_dump(exclude_unset=True))
    except SystemConfigValidationError as error:
        return BaseResponse(code=BusinessCode.VALIDATION_ERROR, message=str(error))

    return BaseResponse(data=masked_configs(db))
