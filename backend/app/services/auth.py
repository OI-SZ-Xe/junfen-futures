# 文件路径: backend/app/services/auth.py
# 用途: 认证服务 —— 注册、登录（含失败锁定）、令牌黑名单（登出失效）。
#
# 设计说明（设计文档 11.1 登录注册 / 文字版 6.4）
# ------------------------------------------------------------------
# 【为什么登录失败锁定放在服务层而不是路由层】
#   锁定需要读写 Redis（跨请求状态），且登录有三个入口（普通登录、导演登录、
#   未来可能的匿名恢复），逻辑必须只有一份，否则某个入口漏加锁定 = 形同虚设。
#
# 【锁定规则】（设计文档原文：登录失败五次锁定十五分钟）
#   连续失败 5 次 → 锁定 900 秒；登录成功即清零计数。
#   计数与锁都以**用户名**为键（不是 IP）：校园场景共用出口 IP，
#   按 IP 锁定会误伤整间教室；按用户名锁定才是设计文档的原意。
#
# 【令牌黑名单（登出）】
#   JWT 是无状态的，签发后无法撤回。为了支持「登出后令牌立即失效」，
#   把该令牌的 jti 写入 Redis 黑名单，TTL 设为令牌剩余有效期 ——
#   TTL 到期后 Redis 自动清理，不会无限增长。
#
#   ⚠️ 已确认的取舍：Redis 不可用时**放行**（fail-open）。
#      理由：行情系统的主流程不该因为缓存故障而拒绝所有已登录用户；
#      代价是 Redis 挂掉的窗口期内，已登出的令牌可能又能用。
#      若你认为「宁可全站不可用也不能放行」，把 _is_token_revoked 的
#      except 分支改成 raise 即可。

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    AppException,
    AuthenticationError,
    ErrorCode,
    InvalidPasswordError,
    RateLimitedError,
    UsernameAlreadyExistsError,
)
from app.core.security import (
    create_token_pair,
    get_token_subject,
    hash_password,
    needs_rehash,
    verify_password,
)
from app.core.config import get_settings
from app.schemas.auth import BCRYPT_MAX_PASSWORD_BYTES
from app.models.base import UserRole
from app.models.user import User
from app.services.position import now_utc

logger = logging.getLogger(__name__)

__all__ = [
    "LOGIN_MAX_FAILURES",
    "LOGIN_LOCK_SECONDS",
    "TokenPairData",
    "normalize_username",
    "get_user_by_username",
    "register_user",
    "authenticate_user",
    "issue_tokens",
    "revoke_token",
    "is_token_revoked",
    "change_password",
    "PASSWORD_MIN_LENGTH",
    "password_changed_key",
    "mark_password_changed",
    "is_token_before_password_change",
    "token_subject_id",
    "failure_key",
    "lock_key",
    "revoked_key",
]

# ===========================================================================
# 规则常量
# ===========================================================================
# 连续登录失败次数上限（设计文档：登录失败五次锁定十五分钟）
LOGIN_MAX_FAILURES: int = 5
# 锁定时长（秒）
LOGIN_LOCK_SECONDS: int = 900


# ===========================================================================
# Redis 键
# ===========================================================================
def failure_key(username: str) -> str:
    """登录失败计数键。"""
    return f"jf:auth:fail:{username.lower()}"


def lock_key(username: str) -> str:
    """登录锁定标记键。"""
    return f"jf:auth:lock:{username.lower()}"


def revoked_key(jti: str) -> str:
    """已失效令牌（黑名单）键。"""
    return f"jf:auth:revoked:{jti}"


def password_changed_key(user_id: int) -> str:
    """「该用户最近一次改密码的时刻」键（epoch 秒）。

    ★★ 为什么需要这个（而不是只把当前令牌加黑名单）
      JWT 是无状态的，改密码后**旧令牌仍然合法**，直到它自然过期。
      本项目的 access token 有效期是 **7 天**（JWT_EXPIRE_MINUTES 默认 10080）——
      也就是说：如果只改密码不做别的，**被窃取的会话会继续可用一周**，
      而用户以为「我改密码就安全了」。这在共享电脑的校园场景尤其糟。

      ⚠️ 逐令牌加黑名单解决不了这个问题：改密时手上只有一个 jti，
         另外几台设备的令牌 jti **根本不知道**。
         因此必须用「**按用户**的时间戳」：令牌签发时间早于该时刻 → 失效。

    ★ 为什么用 Redis 而不是 users 表加一列：
      ① 不必改 schema、不必写迁移；
      ② TTL 天然清理 —— 当最长令牌寿命（access 7 天 / refresh 30 天）
         过去后，所有早于该时刻的令牌都已自然过期，这条记录就没意义了。
    """
    return f"jf:auth:pwdchanged:{int(user_id)}"


# ===========================================================================
# 账号安全：改密码后使旧令牌失效
# ===========================================================================
def _password_changed_ttl_seconds() -> int:
    """标记的存活时长 = 最长令牌寿命 + 一点余量。

    取 refresh 与 access 的较大者：refresh token 有效期更长（默认 30 天），
    若 TTL 只按 access 算，会出现「标记已过期但 refresh 还能用」的窗口 ——
    那正是我们要堵的洞。
    """
    settings = get_settings()
    longest = max(
        int(settings.JWT_REFRESH_EXPIRE_MINUTES),
        int(settings.JWT_EXPIRE_MINUTES),
    )
    return longest * 60 + 60  # 多留 60 秒，避免临界点上刚好漏掉


async def mark_password_changed(redis: Optional[Redis], user_id: int) -> bool:
    """记录「该用户在此时刻改了密码」。

    :return: 是否成功写入（Redis 不可用返回 False）

    ⚠️ 调用方**不要**因为返回 False 而让改密失败：
       密码本身已经改掳（那是用户的目的），只是一个增强失效
       没生效而已。应当提示「已修改，但其它设备可能仍处于登录状态」。
    """
    if redis is None:
        return False

    now_ts = int(datetime.now(tz=timezone.utc).timestamp())
    try:
        await redis.set(
            password_changed_key(user_id),
            str(now_ts),
            ex=_password_changed_ttl_seconds(),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入改密码标记失败（旧令牌可能仍有效）: %s", exc)
        return False


async def is_token_before_password_change(
    redis: Optional[Redis], payload: Dict[str, Any]
) -> bool:
    """该令牌是否**签于**用户最近一次改密码之前（→ 应当失效）。

    Redis 不可用时返回 False（放行）——与 is_token_revoked 保持同一取舍，
    理由见文件头「令牌黑名单」一节：不能因为缓存故障把全部已登录用户踢下线。

    ★★ 比较用 **iat**（签发时间）而不是「当前时间」：
       改密后我们会给当前设备**签发新令牌对**（否则用户自己也被踢下线）；
       新令牌的 iat 晚于改密时刻 → 不会被误杀。
       而其它设备手里的旧令牌 iat 更早 → 正确失效。
    """
    if redis is None:
        return False

    try:
        user_id = token_subject_id(payload)
    except ValueError:
        # 载荷里没有可用的 sub → 交给上层处理（他们会报 InvalidTokenError）
        return False

    try:
        raw = await redis.get(password_changed_key(user_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取改密码标记失败（放行）: %s", exc)
        return False

    if not raw:
        return False

    try:
        changed_at = int(raw)
    except (TypeError, ValueError):
        # 值被写坏（如手动塞了字符串）→ 宁可放行也不要误杀所有登录
        logger.warning("改密码标记值非法（忽略）: %r", raw)
        return False

    iat = payload.get("iat")
    try:
        issued_at = int(iat)
    except (TypeError, ValueError):
        # 没有 iat 的老令牌：无法判定。
        # 选择**放行**而不是失效：否则发一个格式不同的令牌就能把
        # 全部用户踢下线（拒绝服务），代价比「可能漏掉一个旧令牌」大。
        return False

    return issued_at < changed_at


# ===========================================================================
# 工具
# ===========================================================================
def normalize_username(username: str) -> str:
    """用户名规范化：去首尾空格。大小写**保留**（用户名大小写不敏感登录见下）。"""
    return (username or "").strip()


async def get_user_by_username(session: AsyncSession, username: str) -> Optional[User]:
    """按用户名查用户。

    大小写不敏感：用 SQL 的 lower() 比较。这样「小明」与「小明 」不会变成两个账号，
    也让玩家不必记住注册时的大小写。匿名玩家 username 为 NULL，不会被查到。
    """
    clean = normalize_username(username)
    if not clean:
        return None
    stmt = select(User).where(User.username.is_not(None)).where(
        # func.lower 在 PostgreSQL 与 SQLite 上都可用
        func.lower(User.username) == clean.lower()
    )
    return (await session.execute(stmt)).scalars().first()


async def _count_failure(redis: Optional[Redis], username: str) -> int:
    """记一次失败并返回当前失败次数（Redis 不可用时返回 0，即不计数）。"""
    if redis is None:
        return 0
    try:
        key = failure_key(username)
        count = await redis.incr(key)
        # 计数窗口与锁定时长一致：15 分钟内累计 5 次即锁定
        await redis.expire(key, LOGIN_LOCK_SECONDS)
        return int(count)
    except Exception as exc:  # noqa: BLE001 - 计数失败不应阻断登录流程
        logger.warning("记录登录失败次数失败（忽略）: %s", exc)
        return 0


async def _clear_failures(redis: Optional[Redis], username: str) -> None:
    """登录成功后清空失败计数与锁定标记。"""
    if redis is None:
        return
    try:
        await redis.delete(failure_key(username), lock_key(username))
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理登录失败计数失败（忽略）: %s", exc)


async def _is_locked(redis: Optional[Redis], username: str) -> bool:
    """该用户名当前是否被锁定。"""
    if redis is None:
        return False
    try:
        return bool(await redis.exists(lock_key(username)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询登录锁定状态失败（按未锁定处理）: %s", exc)
        return False


async def _lock(redis: Optional[Redis], username: str) -> None:
    """锁定该用户名 LOGIN_LOCK_SECONDS 秒。"""
    if redis is None:
        return
    try:
        await redis.set(lock_key(username), "1", ex=LOGIN_LOCK_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("设置登录锁定失败（忽略）: %s", exc)


# ===========================================================================
# 注册
# ===========================================================================
async def register_user(
    session: AsyncSession,
    username: str,
    password: str,
    email: Optional[str] = None,
) -> User:
    """注册新用户（设计文档 11.1）。

    :param session: 异步会话；只 flush，不 commit（事务由 API 层掌控）
    :param username: 登录名
    :param password: 明文密码（本函数负责哈希，调用方不要预先哈希）
    :param email: 可选邮箱
    :return: 新建的 User（已 flush，可拿到 id）
    :raises UsernameAlreadyExistsError: 用户名已被占用

    角色固定为 player：导演由超级导演在控制台指派，注册接口不能自封导演，
    否则任何玩家都能注册成 director 直接控制行情。
    """
    clean = normalize_username(username)

    # 先查重，给出明确的 409 而不是等数据库唯一约束报错（后者错误信息不友好）
    existing = await get_user_by_username(session, clean)
    if existing is not None:
        raise UsernameAlreadyExistsError(f"用户名 {clean!r} 已被占用")

    user = User(
        username=clean,
        password_hash=hash_password(password),
        role=UserRole.PLAYER,
        email=email,
        # 余额用模型默认值（INITIAL_BALANCE = 100000）
    )
    session.add(user)
    # flush 而非 commit：让 user.id 立即可用，事务提交交给调用方
    await session.flush()
    logger.info("新用户注册成功: id=%s username=%s", user.id, clean)
    return user


# ===========================================================================
# 登录
# ===========================================================================
async def authenticate_user(
    session: AsyncSession,
    username: str,
    password: str,
    redis: Optional[Redis] = None,
    ip: Optional[str] = None,
) -> User:
    """校验用户名密码并返回用户（设计文档 11.1 + 失败锁定）。

    :param session: 异步会话；只 flush，不 commit
    :param username: 登录名
    :param password: 明文密码
    :param redis:   Redis 客户端；None 表示不做锁定与计数（降级模式）
    :param ip:      来源 IP，登录成功后写入 last_ip
    :return: 校验通过的用户
    :raises RateLimitedError:  该用户名已被锁定
    :raises AuthenticationError: 用户名或密码错误

    ⚠️ 安全细节：用户名不存在与密码错误**返回同一个异常**（AuthenticationError），
       错误响应里也不区分二者，避免被用来枚举有效用户名。
    """
    clean = normalize_username(username)

    # ---- 1. 锁定检查（在任何密码计算之前，避免被用来做 CPU 消耗攻击）----
    if await _is_locked(redis, clean):
        raise RateLimitedError(f"登录失败次数过多，账号已锁定 {LOGIN_LOCK_SECONDS // 60} 分钟")

    user = await get_user_by_username(session, clean)

    # ---- 2. 校验密码 ----
    # user 为 None 时也要走一次哈希校验吗？不必：本次不做时序攻击防护的过度设计，
    # 但**日志与响应**必须完全一致，避免泄露用户名是否存在。
    verified = False
    if user is not None and user.password_hash:
        verified = verify_password(password, user.password_hash)

    if not verified or user is None:
        failures = await _count_failure(redis, clean)
        if failures >= LOGIN_MAX_FAILURES:
            await _lock(redis, clean)
            logger.warning("用户 %s 连续登录失败 %d 次，已锁定", clean, failures)
            raise RateLimitedError(
                f"登录失败次数过多，账号已锁定 {LOGIN_LOCK_SECONDS // 60} 分钟"
            )
        raise AuthenticationError(f"用户名或密码错误（还可尝试 {max(LOGIN_MAX_FAILURES - failures, 0)} 次）")

    # ---- 3. 登录成功：清计数、升级哈希成本、更新登录痕迹 ----
    await _clear_failures(redis, clean)

    # bcrypt 成本因子静默升级：旧哈希成本低于当前配置时重算一次
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
        logger.info("用户 %s 的密码哈希成本因子已升级", clean)

    user.last_login = now_utc()
    if ip:
        user.last_ip = ip
    await session.flush()

    logger.info("用户登录成功: id=%s username=%s ip=%s", user.id, clean, ip)
    return user


# ===========================================================================
# 令牌
# ===========================================================================
class TokenPairData(Dict[str, Any]):
    """（已弃用）令牌对结果占位。

    issue_tokens() 现在直接返回 dict，不需要额外类型；
    保留本类仅为兼容可能的旧引用，新代码请直接用 dict 或 schemas.auth.TokenPair。
    """


def issue_tokens(user: User) -> Dict[str, Any]:
    """为该用户签发 access + refresh（设计文档 11.1）。

    载荷里带 role 与 username，好处是前端能直接从令牌解析角色决定菜单，
    不必额外请求 /me；坏处是角色变更后旧令牌里仍是旧角色 ——
    因此**权限判定永远以后端数据库为准**（见 api/deps.get_current_user），
    令牌里的 role 仅供前端展示。
    """
    extra = {"role": user.role.value if isinstance(user.role, UserRole) else str(user.role)}
    if user.username:
        extra["username"] = user.username
    return create_token_pair(user.id, extra)


# ===========================================================================
# 令牌黑名单（登出）
# ===========================================================================
async def revoke_token(redis: Optional[Redis], payload: Dict[str, Any]) -> bool:
    """把令牌加入黑名单（登出）。

    :param payload: 已解码的 JWT 载荷（需要 jti 与 exp）
    :return: 是否成功写入黑名单（Redis 不可用返回 False）

    TTL 取令牌剩余有效期：令牌本身过期后黑名单项就没有意义了，
    让它自动过期，避免 Redis 里堆满永不过期的键。
    """
    if redis is None:
        return False

    jti = payload.get("jti")
    if not jti:
        # 没有 jti 的老令牌无法精确吊销，只能靠过期时间自然失效
        logger.warning("令牌缺少 jti，无法加入黑名单")
        return False

    exp = int(payload.get("exp", 0))
    # 用带时区的 UTC 时间戳比较（exp 是 epoch 秒，与本地时区无关）
    remaining = exp - int(datetime.now(tz=timezone.utc).timestamp())
    if remaining <= 0:
        # 已过期的令牌无需黑名单
        return True

    try:
        await redis.set(revoked_key(str(jti)), "1", ex=remaining)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入令牌黑名单失败（登出可能不生效）: %s", exc)
        return False


async def is_token_revoked(redis: Optional[Redis], payload: Dict[str, Any]) -> bool:
    """该令牌是否已在黑名单中。

    Redis 不可用时返回 False（放行，见文件头说明的取舍）。
    """
    if redis is None:
        return False
    jti = payload.get("jti")
    if not jti:
        return False
    try:
        return bool(await redis.exists(revoked_key(str(jti))))
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询令牌黑名单失败（按未吊销处理）: %s", exc)
        return False


def token_subject_id(payload: Dict[str, Any]) -> int:
    """从载荷里取用户 ID（sub 是字符串，这里转回 int）。

    :raises ValueError: sub 不是合法整数
    """
    subject = get_token_subject(payload)
    try:
        return int(subject)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"令牌 sub 不是合法的用户 ID: {subject!r}") from exc


# ===========================================================================
# 修改密码
# ===========================================================================
# 新密码的最小长度。与注册一致（见 schemas/auth.py 的 Field(min_length=6)）——
# 若这里更宽松，就会出现「改密码能设成 3 位、注册不能」的怪事。
PASSWORD_MIN_LENGTH: int = 6


def change_password(
    user: User,
    old_password: str,
    new_password: str,
) -> None:
    """校验旧密码并替换为新密码（**只改内存对象，不 flush**）。

    :raises InvalidPasswordError: 旧密码不正确（403，见异常类说明）
    :raises AppException:        新密码与旧密码相同 / 太短 / 过长（VALIDATION_ERROR 400）

    为什么放在服务层：
      改密码需要「校验旧密码 → 校验新密码 → 重新哈希」三步的固定顺序，
      且以后可能多入口（导演后台帮人重置、匿名玩家绑定账号）。
      逻辑只有一份才不会出现某个入口漏校验的情况。

    ⚠️ 事务由调用方掌握（本项目约定：服务层只 flush，路由层 commit）。
    """
    # ---- 1. 旧密码校验 ----
    # 用 ``or ""`` 兜底：匿名玩家的 password_hash 可能为 NULL，
    # 此时 verify_password 会拿到空串而直接失败（而不是抛 TypeError）。
    if not verify_password(old_password, user.password_hash or ""):
        logger.warning("修改密码失败：旧密码不正确 user=%s", user.id)
        raise InvalidPasswordError("旧密码不正确")

    # ---- 2. 新密码的基本校验 ----
    # 按**字节**而不是字符：bcrypt 只处理明文前 72 字节（与 schemas/auth.py 一致），
    # 30 个中文字符在 UTF-8 下是 90 字节 —— 按字符数校验会放过去，
    # 然后在 hash_password 阶段抛异常变成 500。
    #
    # ⚠️ 这里必须用 AppException + VALIDATION_ERROR，项目里**没有**
    #    `ValidationError` 这个类（同类校验一律这么写，见 api/trade.py）。
    if len(new_password.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
        raise AppException(
            f"新密码过长（UTF-8 编码后不得超过 {BCRYPT_MAX_PASSWORD_BYTES} 字节）",
            code=ErrorCode.VALIDATION_ERROR,
        )
    if len(new_password) < PASSWORD_MIN_LENGTH:
        raise AppException(
            f"新密码至少 {PASSWORD_MIN_LENGTH} 位",
            code=ErrorCode.VALIDATION_ERROR,
        )

    # ---- 3. 新旧密码不能相同 ----
    # 不是一个「安全策略」而是一个防误操作检查：
    # 用户以为自己改了密码（而实际输入的是旧密码）时，他会以为
    # 「已经防住了那个知道我旧密码的人」—— 实际上什么都没变。
    if new_password == old_password:
        raise AppException(
            "新密码不能与旧密码相同",
            code=ErrorCode.VALIDATION_ERROR,
        )

    # ---- 4. 写入新哈希 ----
    user.password_hash = hash_password(new_password)

