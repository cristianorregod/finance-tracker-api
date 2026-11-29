"""HTTP adapter for identity: routes, request/response schemas and auth dependencies."""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.categories.service import DefaultCategoriesProvisioner
from app.core.clock import Clock, get_clock
from app.core.config import Settings, get_request_settings
from app.core.db import SessionDep
from app.core.errors import AuthenticationError, PermissionDeniedError
from app.core.security import INVALID_ACCESS_TOKEN_MESSAGE, AccessTokenCodec
from app.identity.domain import FULL_ACCESS_SCOPE, Principal, Role, TokenPair, User
from app.identity.infrastructure import SqlAlchemyRefreshTokenRepository, SqlAlchemyUserRepository
from app.identity.service import AuthService, UserService

router = APIRouter(prefix="/v1", tags=["identity"])

SettingsDep = Annotated[Settings, Depends(get_request_settings)]
ClockDep = Annotated[Clock, Depends(get_clock)]

# auto_error=False: missing credentials are reported with our 401 envelope, not FastAPI's.
_bearer_scheme = HTTPBearer(auto_error=False, description="JWT access token")
BearerCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)]


# --- Schemas -----------------------------------------------------------------------------


class LoginRequest(BaseModel):
    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=512)


class TokenPairResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int

    @classmethod
    def from_domain(cls, token_pair: TokenPair) -> "TokenPairResponse":
        return cls(
            access_token=token_pair.access_token,
            refresh_token=token_pair.refresh_token,
            token_type=token_pair.token_type,
            expires_in=token_pair.expires_in,
        )


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    name: str
    role: Role
    timezone: str
    base_currency: str

    @classmethod
    def from_domain(cls, user: User) -> "UserResponse":
        return cls.model_validate(user)


class CreateUserRequest(BaseModel):
    email: str = Field(min_length=1, max_length=320)
    name: str = Field(min_length=1, max_length=200)
    # Length rules live in the domain service so the CLI enforces them too.
    password: str = Field(max_length=1024)
    role: Role = Role.USER
    timezone: str | None = Field(default=None, max_length=64)


# --- Dependencies ------------------------------------------------------------------------


def get_access_token_codec(settings: SettingsDep, clock: ClockDep) -> AccessTokenCodec:
    return AccessTokenCodec(
        secret=settings.auth_jwt_secret.get_secret_value(),
        ttl=timedelta(minutes=settings.access_token_ttl_minutes),
        clock=clock,
    )


AccessTokenCodecDep = Annotated[AccessTokenCodec, Depends(get_access_token_codec)]


def get_auth_service(
    session: SessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    access_tokens: AccessTokenCodecDep,
) -> AuthService:
    return AuthService(
        users=SqlAlchemyUserRepository(session),
        refresh_tokens=SqlAlchemyRefreshTokenRepository(session),
        unit_of_work=session,
        access_tokens=access_tokens,
        clock=clock,
        refresh_token_ttl=timedelta(days=settings.refresh_token_ttl_days),
    )


def get_user_service(session: SessionDep, settings: SettingsDep, clock: ClockDep) -> UserService:
    return UserService(
        users=SqlAlchemyUserRepository(session),
        clock=clock,
        default_timezone=settings.default_timezone,
        provisioner=DefaultCategoriesProvisioner(
            categories=SqlAlchemyCategoryRepository(session), clock=clock
        ),
    )


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
UserServiceDep = Annotated[UserService, Depends(get_user_service)]


def _authenticate_jwt(
    token: str, *, session: Session, access_tokens: AccessTokenCodec
) -> Principal:
    claims = access_tokens.decode(token)
    user = SqlAlchemyUserRepository(session).get_by_id(claims.user_id)
    if user is None or not user.is_active:
        raise AuthenticationError(INVALID_ACCESS_TOKEN_MESSAGE)
    # The role comes from the database, so role changes apply without waiting for expiry.
    return Principal(
        user_id=user.id,
        role=user.role,
        scopes=frozenset({FULL_ACCESS_SCOPE}),
        auth_method="jwt",
    )


def get_current_principal(
    credentials: BearerCredentials,
    session: SessionDep,
    access_tokens: AccessTokenCodecDep,
) -> Principal:
    """Resolve the caller. Routers only depend on this, so new auth methods (API keys in
    Phase 4) are added here without touching any router."""
    if credentials is None:
        raise AuthenticationError("Not authenticated")
    return _authenticate_jwt(credentials.credentials, session=session, access_tokens=access_tokens)


CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


def require_admin(principal: CurrentPrincipal) -> Principal:
    if not principal.is_admin:
        raise PermissionDeniedError("Administrator role required")
    return principal


AdminPrincipal = Annotated[Principal, Depends(require_admin)]


# --- Routes ------------------------------------------------------------------------------


@router.post("/auth/login", response_model=TokenPairResponse)
def login(payload: LoginRequest, auth: AuthServiceDep) -> TokenPairResponse:
    return TokenPairResponse.from_domain(auth.login(payload.email, payload.password))


@router.post("/auth/refresh", response_model=TokenPairResponse)
def refresh(payload: RefreshTokenRequest, auth: AuthServiceDep) -> TokenPairResponse:
    return TokenPairResponse.from_domain(auth.refresh(payload.refresh_token))


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(payload: RefreshTokenRequest, auth: AuthServiceDep) -> Response:
    auth.logout(payload.refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=UserResponse)
def read_current_user(principal: CurrentPrincipal, users: UserServiceDep) -> UserResponse:
    user = users.get_user(principal.user_id)
    if user is None:
        raise AuthenticationError(INVALID_ACCESS_TOKEN_MESSAGE)
    return UserResponse.from_domain(user)


@router.post("/users", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: CreateUserRequest, _admin: AdminPrincipal, users: UserServiceDep
) -> UserResponse:
    user = users.create_user(
        email=payload.email,
        name=payload.name,
        password=payload.password,
        role=payload.role,
        timezone=payload.timezone,
    )
    return UserResponse.from_domain(user)
