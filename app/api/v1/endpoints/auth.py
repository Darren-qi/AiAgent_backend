"""Auth endpoint module

2026-12-10 阶段2（邮箱验证码闭环）：
- POST /email-code            发验证码（register/reset/bind；限频、防枚举、IP 溯源）
- POST /register              改造：邮箱验证码必填，验证通过才建号（email_verified=True）
- POST /password-reset        改造：发重置验证码（邮箱不存在也统一成功话术，防枚举）
- POST /password-reset/confirm 新增：验证码 + 新密码完成重置（补全原空实现）
- POST /bind-email            新增：登录态绑定邮箱（SSO/存量账号补绑）
"""

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field

from app.api.deps import CurrentUser, DBSession, OptionalCurrentUser
from app.core.email_service import (
    CodeVerifyError,
    EmailNotConfiguredError,
    EmailSendError,
    EmailVerificationService,
    RateLimitError,
)
from app.core.exceptions import (
    EmailAlreadyExistsException,
    UnauthorizedException,
)
from app.core.security import hash_password
from app.schemas.common import SuccessResponse
from app.schemas.token import Token, TokenRefreshRequest
from app.schemas.user import UserCreate, UserResponse
from app.services.auth import AuthService
from app.services.user import UserService


class LoginRequest(BaseModel):
    username_or_email: str
    password: str


class EmailCodeRequest(BaseModel):
    email: EmailStr
    purpose: str  # register | reset | bind


class RegisterRequest(UserCreate):
    """注册请求：UserCreate（email 必填、密码≥8）+ 邮箱验证码"""

    email_code: str = Field(min_length=1, max_length=16, description="邮箱验证码")


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirmRequest(BaseModel):
    email: EmailStr
    code: str = Field(min_length=1, max_length=16)
    new_password: str = Field(min_length=8, max_length=128)


class BindEmailRequest(BaseModel):
    email: EmailStr
    code: str = Field(min_length=1, max_length=16)


router = APIRouter()

_PURPOSES = ("register", "reset", "bind")


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _send_code_or_raise(
    svc: EmailVerificationService, email: str, purpose: str, ip: str | None
) -> None:
    """发码并把服务层异常翻译成 HTTP 语义。"""
    try:
        await svc.send_code(email, purpose, ip)
    except RateLimitError as e:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e))
    except EmailNotConfiguredError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="邮件服务未配置，请联系管理员",
        )
    except EmailSendError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="验证码发送失败，请稍后重试",
        )


@router.post("/email-code", response_model=SuccessResponse)
async def send_email_code(
    body: EmailCodeRequest,
    request: Request,
    db: DBSession,
    current_user: OptionalCurrentUser = None,
) -> SuccessResponse:
    """发送邮箱验证码（register/reset 匿名可调；bind 需登录）"""
    if body.purpose not in _PURPOSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="无效的验证码用途"
        )
    email = str(body.email)
    user_service = UserService(db)
    svc = EmailVerificationService(db)

    if body.purpose == "register":
        if await user_service.get_user_by_email(email):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="该邮箱已注册"
            )
    elif body.purpose == "reset":
        # 防枚举：邮箱不存在不真发，响应与存在时一致
        if not await user_service.get_user_by_email(email):
            return SuccessResponse(message="若该邮箱已注册，验证码已发送")
    elif body.purpose == "bind":
        if current_user is None:
            raise UnauthorizedException(detail="请登录后再绑定邮箱")
        existing = await user_service.get_user_by_email(email)
        if existing is not None and existing.id != current_user["id"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="该邮箱已被其他账号绑定"
            )

    await _send_code_or_raise(svc, email, body.purpose, _client_ip(request))
    return SuccessResponse(message="验证码已发送")


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(user_data: RegisterRequest, db: DBSession) -> UserResponse:
    auth_service = AuthService(db)
    user, token = await auth_service.register(user_data, user_data.email_code)
    return UserResponse.model_validate(user)


@router.post("/login", response_model=Token)
async def login(request: LoginRequest, db: DBSession) -> Token:
    auth_service = AuthService(db)
    user, token = await auth_service.login(request.username_or_email, request.password)
    return token


@router.post("/refresh", response_model=Token)
async def refresh_token(request: TokenRefreshRequest, db: DBSession) -> Token:
    auth_service = AuthService(db)
    return await auth_service.refresh_token(request.refresh_token)


@router.post("/logout", response_model=SuccessResponse)
async def logout(current_user: CurrentUser) -> SuccessResponse:
    return SuccessResponse(message="logged out successfully")


@router.post("/password-reset", response_model=SuccessResponse)
async def request_password_reset(
    body: PasswordResetRequest, request: Request, db: DBSession
) -> SuccessResponse:
    """请求找回密码：发验证码（防枚举统一话术）"""
    email = str(body.email)
    user_service = UserService(db)
    if not await user_service.get_user_by_email(email):
        return SuccessResponse(message="若该邮箱已注册，验证码已发送")
    svc = EmailVerificationService(db)
    await _send_code_or_raise(svc, email, "reset", _client_ip(request))
    return SuccessResponse(message="若该邮箱已注册，验证码已发送")


@router.post("/password-reset/confirm", response_model=SuccessResponse)
async def confirm_password_reset(
    body: PasswordResetConfirmRequest, db: DBSession
) -> SuccessResponse:
    """验证码 + 新密码完成重置（码校验成功即作废，一次性）"""
    svc = EmailVerificationService(db)
    try:
        ok = await svc.verify_code(str(body.email), "reset", body.code)
    except CodeVerifyError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="验证码错误或已过期"
        )

    user_service = UserService(db)
    user = await user_service.get_user_by_email(str(body.email))
    if user is None:
        # 码能过校验说明曾发过码；账号被删等极端情况统一话术
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="验证码错误或已过期"
        )
    user.hashed_password = hash_password(body.new_password)
    user.password_reset_token = None
    user.password_reset_expires = None
    await db.commit()
    return SuccessResponse(message="密码已重置，请登录")


@router.post("/bind-email", response_model=UserResponse)
async def bind_email(
    body: BindEmailRequest,
    current_user: CurrentUser,
    db: DBSession,
) -> UserResponse:
    """登录态绑定邮箱（验证码 purpose=bind）"""
    svc = EmailVerificationService(db)
    try:
        ok = await svc.verify_code(str(body.email), "bind", body.code)
    except CodeVerifyError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="验证码错误或已过期"
        )

    user_service = UserService(db)
    user = await user_service.get_user_by_id(current_user["id"])
    if user is None:
        raise UnauthorizedException(detail="用户不存在，请重新登录")
    existing = await user_service.get_user_by_email(str(body.email))
    if existing is not None and existing.id != user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="该邮箱已被其他账号绑定"
        )
    user.email = str(body.email)
    user.email_verified = True
    await db.commit()
    return UserResponse.model_validate(user)


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(
    current_user: CurrentUser,
    db: DBSession,
) -> UserResponse:
    user_service = UserService(db)
    user = await user_service.get_user_by_id(current_user["id"])
    if user is None:
        raise UnauthorizedException(detail="用户不存在，请重新登录")
    return UserResponse.model_validate(user)
