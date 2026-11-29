"""HTTP adapter for identity: routes, request/response schemas and auth dependencies."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.categories.service import DefaultCategoriesProvisioner
from app.core.api import ResourceId
from app.core.clock import Clock, get_clock
from app.core.config import Settings, get_request_settings
from app.core.db import SessionDep
from app.core.errors import AuthenticationError, PermissionDeniedError, RateLimitedError
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import (
    API_KEY_MARKER,
    INVALID_ACCESS_TOKEN_MESSAGE,
    AccessTokenCodec,
    is_api_key,
)
from app.identity.domain import FULL_ACCESS_SCOPE, ApiKey, Principal, Role, Scope, TokenPair, User
from app.identity.infrastructure import (
    SqlAlchemyApiKeyRepository,
    SqlAlchemyApiKeyUsage,
    SqlAlchemyRefreshTokenRepository,
    SqlAlchemyUserRepository,
)
from app.identity.service import ApiKeyService, AuthService, CreatedApiKey, UserService

router = APIRouter(prefix="/v1", tags=["identity"])

SettingsDep = Annotated[Settings, Depends(get_request_settings)]
ClockDep = Annotated[Clock, Depends(get_clock)]

# auto_error=False: missing credentials are reported with our 401 envelope, not FastAPI's.
_bearer_scheme = HTTPBearer(
    auto_error=False, description="JWT access token, or an API key (`ftk_...`)"
)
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


class CreateApiKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=200)
    scopes: list[Scope] = Field(min_length=1, max_length=len(Scope))
    # Optional; must be in the future and include a timezone.
    expires_at: AwareDatetime | None = None


class ApiKeyResponse(BaseModel):
    id: int
    name: str
    # Public part of the key, e.g. "ftk_ab12cd34".
    prefix: str
    scopes: list[Scope]
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None

    @classmethod
    def from_domain(cls, api_key: ApiKey) -> "ApiKeyResponse":
        return cls(
            id=api_key.id,
            name=api_key.name,
            prefix=f"{API_KEY_MARKER}{api_key.prefix}",
            scopes=list(api_key.scopes),
            created_at=api_key.created_at,
            expires_at=api_key.expires_at,
            last_used_at=api_key.last_used_at,
        )


class CreatedApiKeyResponse(ApiKeyResponse):
    # The whole key. Returned only here: store it now, it cannot be shown again.
    key: str

    @classmethod
    def from_created(cls, created: CreatedApiKey) -> "CreatedApiKeyResponse":
        listed = ApiKeyResponse.from_domain(created.api_key)
        return cls(**listed.model_dump(), key=created.plaintext)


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


def get_api_key_service(session: SessionDep, clock: ClockDep, request: Request) -> ApiKeyService:
    return ApiKeyService(
        api_keys=SqlAlchemyApiKeyRepository(session),
        users=SqlAlchemyUserRepository(session),
        usage=SqlAlchemyApiKeyUsage(request.app.state.session_factory),
        clock=clock,
    )


def get_rate_limiter(request: Request) -> SlidingWindowRateLimiter:
    return request.app.state.api_key_rate_limiter


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
UserServiceDep = Annotated[UserService, Depends(get_user_service)]
ApiKeyServiceDep = Annotated[ApiKeyService, Depends(get_api_key_service)]
RateLimiterDep = Annotated[SlidingWindowRateLimiter, Depends(get_rate_limiter)]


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


def _authenticate_api_key(
    raw_key: str, *, api_keys: ApiKeyService, limiter: SlidingWindowRateLimiter
) -> Principal:
    api_key, user = api_keys.authenticate(raw_key)
    retry_after = limiter.hit(api_key.id)
    if retry_after is not None:
        raise RateLimitedError(
            "Too many requests with this API key; try again later", retry_after=retry_after
        )
    return Principal(
        user_id=user.id,
        role=user.role,
        scopes=frozenset(scope.value for scope in api_key.scopes),
        auth_method="api_key",
        api_key_id=api_key.id,
    )


def get_current_principal(
    credentials: BearerCredentials,
    session: SessionDep,
    access_tokens: AccessTokenCodecDep,
    api_keys: ApiKeyServiceDep,
    limiter: RateLimiterDep,
) -> Principal:
    """Resolve the caller from ``Authorization: Bearer <JWT | ftk_... API key>``. Routers only
    depend on the resulting Principal, never on how the caller authenticated."""
    if credentials is None:
        raise AuthenticationError("Not authenticated")
    token = credentials.credentials
    if is_api_key(token):
        return _authenticate_api_key(token, api_keys=api_keys, limiter=limiter)
    return _authenticate_jwt(token, session=session, access_tokens=access_tokens)


CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


def require_session(principal: CurrentPrincipal) -> Principal:
    """Only an interactive session (JWT): managing keys, accounts, categories and admin work
    stays out of reach of a leaked API key."""
    if principal.auth_method != "jwt":
        raise PermissionDeniedError("API keys cannot use this endpoint; sign in to the app")
    return principal


SessionPrincipal = Annotated[Principal, Depends(require_session)]


def require_scope(scope: Scope) -> Callable[[Principal], Principal]:
    """Dependency that lets through sessions (full access) and API keys with ``scope``."""

    def dependency(principal: CurrentPrincipal) -> Principal:
        if not principal.has_scope(scope):
            raise PermissionDeniedError(f"This API key lacks the {scope.value} scope")
        return principal

    dependency.__name__ = f"require_{scope.name.lower()}"
    return dependency


# Each callable is created once, so FastAPI resolves a dependency only once per request.
TransactionsWriter = Annotated[Principal, Depends(require_scope(Scope.TRANSACTIONS_WRITE))]
TransactionsReader = Annotated[Principal, Depends(require_scope(Scope.TRANSACTIONS_READ))]
AccountsReader = Annotated[Principal, Depends(require_scope(Scope.ACCOUNTS_READ))]
ReportsReader = Annotated[Principal, Depends(require_scope(Scope.REPORTS_READ))]


def require_admin(principal: SessionPrincipal) -> Principal:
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


@router.post("/api-keys", response_model=CreatedApiKeyResponse, status_code=status.HTTP_201_CREATED)
def create_api_key(
    payload: CreateApiKeyRequest,
    principal: SessionPrincipal,
    api_keys: ApiKeyServiceDep,
    response: Response,
) -> CreatedApiKeyResponse:
    created = api_keys.create_key(
        principal.user_id,
        name=payload.name,
        scopes=payload.scopes,
        expires_at=payload.expires_at,
    )
    # The body holds a secret: no cache may keep it.
    response.headers["Cache-Control"] = "no-store"
    return CreatedApiKeyResponse.from_created(created)


@router.get("/api-keys", response_model=list[ApiKeyResponse])
def list_api_keys(principal: SessionPrincipal, api_keys: ApiKeyServiceDep) -> list[ApiKeyResponse]:
    found = api_keys.list_keys(principal.user_id)
    return [ApiKeyResponse.from_domain(api_key) for api_key in found]


@router.delete("/api-keys/{api_key_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_api_key(
    api_key_id: ResourceId, principal: SessionPrincipal, api_keys: ApiKeyServiceDep
) -> Response:
    api_keys.revoke_key(principal.user_id, api_key_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
