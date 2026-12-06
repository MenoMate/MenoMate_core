import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_current_user
from app.db.session import get_db
from app.services.account_data import (
    AccountDeletionUnavailable,
    delete_auth_user,
    ensure_auth_cascade,
    export_account_records,
)

router = APIRouter(prefix="/account", tags=["Account data"])


@router.get("/export", summary="Export the signed-in user's saved application records")
async def export_account(
    response: Response,
    user_id: uuid.UUID = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return {"format_version": 1, "records": await export_account_records(db, user_id)}


@router.delete("", status_code=status.HTTP_204_NO_CONTENT, summary="Delete the signed-in account")
async def delete_account(
    user_id: uuid.UUID = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    try:
        await ensure_auth_cascade(db)
        await delete_auth_user(user_id)
    except AccountDeletionUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account deletion could not be confirmed. Try again later.",
        ) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)
