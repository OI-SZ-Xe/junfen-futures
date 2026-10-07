# 文件路径: backend/app/core/security.py
# 用途: 密码哈希（bcrypt cost=12）与 JWT（access / refresh）签发、校验。
# 依赖: bcrypt>=4.1, python-jose[cryptography]>=3.3
# 说明: 直接调用 bcrypt 库，不使用 passlib —— passlib 1.7 与 bcrypt>=4.1 存在
#       已知的 __about__ 兼容告警/报错，直接用官方库更稳。

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Final, Literal, Optional, Union

import bcrypt
from jose import jwt
from jose.exceptions import ExpiredSignatureError, JWTError

from app.core.config import get_settings
from app.core.exceptions import InvalidTokenError, TokenExpiredError

settings = get_settings()

# 令牌类型
TokenType = Literal["access", "refresh"]
ACCESS_TOKEN_TYPE: Final[str] = "access"
REFRESH_TOKEN_TYPE: Final[str] = "refresh"

# bcrypt 成本因子（设计约定 12）
BCRYPT_ROUNDS: Final[int] = 12

# bcrypt 只处理明文的前 72 字节，超出部分会被静默截断，这里显式拒绝
BCRYPT_MAX_BYTES: Final[int] = 72

# 不允许调用方覆盖的核心声明
_RESERVED_CLAIMS: Final[frozenset[str]] = frozenset(
    {"sub", "type", "iat", "exp", "jti"}
)

SubjectType = Union[str, int]


# ===========================================================================
# 密码哈希
# ===========================================================================
def _encode_password(password: str) -> bytes:
    """把明文密码编码为 bcrypt 可处理的字节串，并做长度/空值校验。"""
    if not isinstance(password, str) or password == "":
        raise ValueError("密码不能为空")
    raw = password.encode("utf-8")
    if len(raw) > BCRYPT_MAX_BYTES:
        raise ValueError(
            f"密码过长：bcrypt 仅处理前 {BCRYPT_MAX_BYTES} 字节，请缩短密码"
        )
    return raw


def hash_password(password: str) -> str:
    """使用 bcrypt(cost=12) 生成密码哈希，返回 str 便于直接入库。"""
    hashed = bcrypt.hashpw(_encode_password(password), bcrypt.gensalt(rounds=BCRYPT_ROUNDS))
    return hashed.decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """校验明文密码与哈希是否匹配。任何异常一律视为校验失败。"""
    if not plain_password or not hashed_password:
        return False
    try:
        return bcrypt.checkpw(
            _encode_password(plain_password), hashed_password.encode("utf-8")
        )
    except (ValueError, TypeError):
        return False


def needs_rehash(hashed_password: str) -> bool:
    """判断已有哈希的成本因子是否低于当前配置。

    登录成功后若返回 True，可用 hash_password 重新计算并存回，
    实现成本因子静默升级。bcrypt 哈希格式：$2b$<cost>$<salt+hash>
    """
    parts = hashed_password.split("$")
    if len(parts) < 4:
        return True
    try:
        current_rounds = int(parts[2])
    except ValueError:
        return True
    return current_rounds < BCRYPT_ROUNDS


# ===========================================================================
# JWT 签发
# ===========================================================================
def _now() -> datetime:
    """当前 UTC 时间（带时区，避免 naive/aware 混用）。"""
    return datetime.now(tz=timezone.utc)


def _create_token(
    subject: SubjectType,
    token_type: TokenType,
    expires_minutes: int,
    extra_claims: Optional[Dict[str, Any]] = None,
) -> str:
    """内部通用签发函数。"""
    now = _now()
    payload: Dict[str, Any] = {
        "sub": str(subject),  # JWT 规范要求 sub 为字符串
        "type": token_type,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=expires_minutes)).timestamp()),
        "jti": uuid.uuid4().hex,  # 便于后续实现黑名单/登出失效
    }
    if extra_claims:
        claims = dict(extra_claims)
        for key in _RESERVED_CLAIMS:
            claims.pop(key, None)  # 禁止覆盖核心声明
        payload.update(claims)
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def create_access_token(
    subject: SubjectType, extra_claims: Optional[Dict[str, Any]] = None
) -> str:
    """签发访问令牌，有效期 JWT_EXPIRE_MINUTES（默认 7 天）。

    extra_claims 常用于携带 role / username / is_anonymous / channel_id。
    """
    return _create_token(
        subject, ACCESS_TOKEN_TYPE, settings.JWT_EXPIRE_MINUTES, extra_claims
    )


def create_refresh_token(
    subject: SubjectType, extra_claims: Optional[Dict[str, Any]] = None
) -> str:
    """签发刷新令牌，有效期 JWT_REFRESH_EXPIRE_MINUTES（默认 30 天）。

    刷新令牌只应携带最小信息（默认仅 sub），避免泄露过多身份数据。
    """
    return _create_token(
        subject, REFRESH_TOKEN_TYPE, settings.JWT_REFRESH_EXPIRE_MINUTES, extra_claims
    )


def create_token_pair(
    subject: SubjectType, extra_claims: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """同时签发 access + refresh，并返回有效秒数供前端排期刷新。"""
    return {
        "access_token": create_access_token(subject, extra_claims),
        "refresh_token": create_refresh_token(subject),
        "token_type": "bearer",
        "expires_in": settings.jwt_expire_seconds,
        "refresh_expires_in": settings.jwt_refresh_expire_seconds,
    }


# ===========================================================================
# JWT 校验
# ===========================================================================
def decode_token(token: str, *, verify_exp: bool = True) -> Dict[str, Any]:
    """解析并校验 JWT 签名与声明。

    :raises TokenExpiredError: 令牌过期
    :raises InvalidTokenError: 签名错误、格式非法、缺少必需声明
    """
    if not token:
        raise InvalidTokenError("缺少令牌")
    try:
        return jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
            options={
                "verify_signature": True,
                "verify_exp": verify_exp,
                "require_exp": True,
                "require_sub": True,
            },
        )
    except ExpiredSignatureError as exc:
        raise TokenExpiredError() from exc
    except JWTError as exc:
        raise InvalidTokenError(f"令牌无效：{exc}") from exc


def verify_access_token(token: str) -> Dict[str, Any]:
    """校验并返回 access token 载荷，类型不符直接拒绝。"""
    payload = decode_token(token)
    if payload.get("type") != ACCESS_TOKEN_TYPE:
        raise InvalidTokenError("令牌类型错误，需要 access token")
    return payload


def verify_refresh_token(token: str) -> Dict[str, Any]:
    """校验并返回 refresh token 载荷，类型不符直接拒绝。"""
    payload = decode_token(token)
    if payload.get("type") != REFRESH_TOKEN_TYPE:
        raise InvalidTokenError("令牌类型错误，需要 refresh token")
    return payload


def get_token_subject(payload: Dict[str, Any]) -> str:
    """从载荷中取出 sub，缺失即视为无效令牌。"""
    subject = payload.get("sub")
    if not subject:
        raise InvalidTokenError("令牌缺少 sub 声明")
    return str(subject)


def get_token_expires_in(payload: Dict[str, Any]) -> int:
    """返回令牌剩余有效秒数（已过期返回 0）。"""
    exp = payload.get("exp")
    if not exp:
        return 0
    remaining = int(exp) - int(_now().timestamp())
    return max(remaining, 0)
