# 文件路径: backend/app/schemas/auth.py
# 用途: 注册 / 登录 / 刷新令牌 / 登出的请求与响应模型。
#
# 设计说明
# ------------------------------------------------------------------
# 【密码长度为什么要按「字节」再校验一次】
#   bcrypt 只处理明文的前 72 字节，超出部分会被静默截断
#   （core/security.py 里已显式拒绝）。若前端传 30 个中文字符
#   （UTF-8 下 90 字节），只按字符数校验会放过去，然后在哈希阶段抛异常 → 500。
#   因此在 schema 里按字节校验，返回清晰的 422 而不是 500。
#
# 【用户名字符集不做限制】
#   设计文档未规定用户名字符集，因此不擅自发明白名单规则。
#   这里只做三件事：去首尾空格、禁止空串、限制长度 3~32（与 users.username 的
#   VARCHAR(32) 对齐）。含空格的名字会被拒绝（否则日志与邀请码容易看混）。

from __future__ import annotations

from typing import Optional

from pydantic import Field, field_validator

from app.schemas.common import OrmModel
from app.schemas.user import UserProfile

__all__ = [
    "RegisterRequest",
    "LoginRequest",
    "RefreshRequest",
    "LogoutRequest",
    "ChangePasswordRequest",
    "TokenPair",
    "LoginResponse",
    "ChangePasswordResponse",
    "BCRYPT_MAX_PASSWORD_BYTES",
    "USERNAME_MIN_LENGTH",
    "USERNAME_MAX_LENGTH",
]

# bcrypt 上限（见 core/security.BCRYPT_MAX_BYTES）
BCRYPT_MAX_PASSWORD_BYTES: int = 72

# 用户名长度：与 users.username 的 VARCHAR(32) 对齐
USERNAME_MIN_LENGTH: int = 3
USERNAME_MAX_LENGTH: int = 32


# ⚠️ 这里**没有**用 Mixin 承载公共校验，而是用模块级函数 + 各模型内联 validator。
#    原因：pydantic v2 只收集 BaseModel 子类 MRO 上的 field_validator，
#    把 field_validator 写进普通 Mixin 可能**静默不生效**（不报错、不校验），
#    这类「看起来在校验、其实没有」的坑比显式重复代码危险得多。
def _clean_username(value: str) -> str:
    """去首尾空格并校验：非空、不含空格、长度 3~32（与 VARCHAR(32) 对齐）。"""
    username = value.strip()
    if not username:
        raise ValueError("用户名不能为空")
    if any(ch.isspace() for ch in username):
        raise ValueError("用户名不能包含空格")
    if not (USERNAME_MIN_LENGTH <= len(username) <= USERNAME_MAX_LENGTH):
        raise ValueError(f"用户名长度需在 {USERNAME_MIN_LENGTH}~{USERNAME_MAX_LENGTH} 个字符之间")
    return username


def _check_password_bytes(value: str) -> str:
    """校验密码非空且 UTF-8 字节数不超过 bcrypt 的 72 字节上限。"""
    if not value:
        raise ValueError("密码不能为空")
    if len(value.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(f"密码过长（UTF-8 编码后不得超过 {BCRYPT_MAX_PASSWORD_BYTES} 字节）")
    return value


class RegisterRequest(OrmModel):
    """POST /api/auth/register 请求体。"""

    username: str = Field(description="登录名，3~32 字符")
    password: str = Field(min_length=6, max_length=64, description="密码，至少 6 位")
    email: Optional[str] = Field(default=None, max_length=128, description="邮箱，可选")

    @field_validator("username")
    @classmethod
    def _validate_username(cls, value: str) -> str:
        return _clean_username(value)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return _check_password_bytes(value)


class LoginRequest(OrmModel):
    """POST /api/auth/login 请求体。"""

    username: str = Field(description="登录名")
    password: str = Field(description="密码")

    @field_validator("username")
    @classmethod
    def _validate_username(cls, value: str) -> str:
        # 登录时不做长度校验：长度不符也应该正常返回「用户名或密码错误」，
        # 而不是 422（否则会把「用户名是否存在」的差异暴露给攻击者）
        return value.strip()

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        if not value:
            raise ValueError("密码不能为空")
        return value


class RefreshRequest(OrmModel):
    """POST /api/auth/refresh 请求体。"""

    refresh_token: str = Field(min_length=1, description="刷新令牌")


class LogoutRequest(OrmModel):
    """POST /api/auth/logout 请求体。"""

    refresh_token: Optional[str] = Field(
        default=None,
        description="刷新令牌；一并传入可同时把它加入黑名单，否则仅登出当前访问令牌",
    )


class TokenPair(OrmModel):
    """令牌对（access + refresh）及其有效秒数。"""

    access_token: str = Field(description="访问令牌")
    refresh_token: str = Field(description="刷新令牌")
    token_type: str = Field(default="bearer", description="令牌类型，固定 bearer")
    expires_in: int = Field(description="访问令牌有效秒数")
    refresh_expires_in: int = Field(description="刷新令牌有效秒数")


class ChangePasswordRequest(OrmModel):
    """POST /api/auth/change-password 请求体。

    ★ 为什么把长度校验写在 Field 上而不是只依赖服务层：
      写在 Field 上会直接变成 **422**（带字段定位），前端能把错误
      精确显示在对应输入框；而服务层抛的是 400，只能整体提示。
      服务层仍然会再查一次 —— 因为服务层还要被非 HTTP 入口调用（未来可能的
      后台代重置），不能依赖 pydantic。

    ⚠️ 上界 72 是**字节**而不是字符（见下方 validator 的说明）。
       这里写 max_length=64 是粗筛（64 个 ASCII 字符 = 64 字节，安全），
       真正的中文超长判定在 validator 里按字节算。
    """

    old_password: str = Field(min_length=1, max_length=64, description="当前密码")
    new_password: str = Field(min_length=6, max_length=64, description="新密码，至少 6 位")

    @field_validator("new_password")
    @classmethod
    def _validate_new_password(cls, value: str) -> str:
        """按 UTF-8 **字节数**校验新密码（bcrypt 只处理前 72 字节）。

        为什么不能只靠 max_length=64：
          64 个中文字符在 UTF-8 下是 192 字节，而 bcrypt 只取前 72 字节 ——
          超出部分会被**静默丢弃**，于是「两次输入的密码后段不同」也能登录。
          这个坑很隐：不报错、只是认证行为变得难以预测。
        """
        if not value:
            raise ValueError("新密码不能为空")
        if len(value.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
            raise ValueError(
                f"新密码过长（UTF-8 编码后不得超过 {BCRYPT_MAX_PASSWORD_BYTES} 字节）"
            )
        return value


class ChangePasswordResponse(TokenPair):
    """改密码成功后的返回体。

    ★★ 为什么要**返回新的令牌对**（而不是只返回一条 message）
      改密码会让「签于此刻之前的令牌」全部失效（见 services/auth.py 的
      `is_token_before_password_change`）。若只返回消息，那么**当前这台设备**
      手里的 access token 也是改密之前签的 → 下一个请求就会 401，
      用户刚改完密码就被踢到登录页 —— 他会以为「改密码把账号弄坏了」。

      因此改密成功后立即签发新令牌对，前端无感替换：
        · 当前设备：拿着新令牌继续用，不掉线
        · 其它设备：旧令牌 iat 早于改密时刻 → 下一次请求即 401
      一举两得，而且这是业界标准做法（GitHub、Google 都是这么做的）。

    `revoked_others` 告知前端「其它设备的失效是否确实生效了」：
      若 Redis 不可用，标记写不进去 → 返回 False。
      此时必须**如实告诉用户**「已改密码，但其它设备的登录状态可能仍然有效」,
      而不是笼统地说「您已被安全登出」。
    """

    revoked_others: bool = Field(
        description="其它设备的旧登录是否已失效（Redis 不可用时为 false）"
    )
    message: str = Field(default="密码修改成功")


class LoginResponse(TokenPair):
    """登录成功（注册接口也复用本模型）。

    文字版 11.1：「注册后，系统发一个访问令牌和一个刷新令牌」，
    因此注册与登录返回同一结构，前端注册成功后可直接进入游戏。
    附带 user 字段是为了让前端一次拿到用户信息，少发一次 /me 请求。
    """

    user: UserProfile = Field(description="当前登录用户")
