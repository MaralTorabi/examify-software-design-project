from fastapi import APIRouter, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from api.exception_handlers import error_response
from api.storage import unit_of_work
from domain.persistence.models import UserModel

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live")
def live():
    return {"status": "ok"}


@router.get("/ready")
def ready(request: Request):
    try:
        with unit_of_work(request) as uow:
            uow.session.execute(select(UserModel.id).limit(1))
    except SQLAlchemyError:
        return error_response(request, 503, "NOT_READY", "The database is unavailable.")
    return {"status": "ready"}
