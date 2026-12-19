import re
from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from api.auth import DUMMY_PASSWORD_HASH, hash_password, issue_token, public_user, verify_password
from api.storage import unit_of_work
from core.errors import AuthenticationError, ConflictError, ValidationError
from core.schemas import TokenResponse, UserOut
from domain.persistence.models import UserModel

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class Credentials(BaseModel):
    email: Annotated[str, Field(max_length=254)]
    password: Annotated[str, Field(min_length=8, max_length=128)]


@router.post("/register", status_code=201)
def register(body: Credentials, request: Request) -> UserOut:
    email = body.email.strip().casefold()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise ValidationError("Enter a valid email address.")
    user = UserModel(email_normalized=email, password_hash=hash_password(body.password))
    with unit_of_work(request, write=True) as uow:
        if uow.users.get_by_email(email) is not None:
            raise ConflictError("An account already exists for this email.")
        uow.users.add(user)
        uow.session.flush()
        return public_user(user)


@router.post("/login")
def login(body: Credentials, request: Request) -> TokenResponse:
    with unit_of_work(request) as uow:
        user = uow.users.get_by_email(body.email)
    stored_hash = user.password_hash if user and user.is_active else DUMMY_PASSWORD_HASH
    if not verify_password(body.password, stored_hash) or user is None or not user.is_active:
        raise AuthenticationError("Invalid email or password.")
    return issue_token(
        user.id,
        request.app.state.jwt_secret,
        request.app.state.settings.jwt_expire_minutes,
    )
