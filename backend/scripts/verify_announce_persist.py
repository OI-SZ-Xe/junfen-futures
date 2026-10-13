# 文件路径: backend/scripts/verify_announce_persist.py
# 用途: **独立验证脚本**（不依赖 pytest）—— 校验 P1-5：导演公告「既要广播、也要落库」。
#
# 为什么是独立脚本
# ------------------------------------------------------------------
#   本项目当前约定：这一轮**不跑 pytest**（用户要求），
#   改用「独立脚本 + 真实应用 + 真实数据库 + 源码接线」。
#
# 验什么（五段）
# ------------------------------------------------------------------
#   A 服务层：`services.publish_announcement()` 真的写 news 行（source/kind/ts 全对）
#   B 接口层：`POST /api/director/announce` → 广播 + 落库，且返回值不变（向后兼容）
#   C ★ 玩家能拉到：`GET /api/channel/{id}/news` **含**这条公告
#      （这正是彩排里失败的那一步 —— 修复前接口 200、但新闻列表里没有）
#   D 两条路径一致：REST 与 WS 都走同一个函数（否则又成两套口径，docs/09 S8）
#   E WS 那条路**必须显式 commit**（ws_db 从不提交，漏了就“日志说发了、库里没有”）
#
# 用法（在 backend/ 目录下）
# ------------------------------------------------------------------
#   ..\.venv\Scripts\python.exe scripts\verify_announce_persist.py

from __future__ import annotations

import ast
import asyncio
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # pragma: no cover - Windows 控制台默认 GBK，中文输出会直接崩
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (BACKEND_ROOT, Path.cwd()):
    if (_candidate / "app").is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from sqlalchemy import select  # noqa: E402

from app.models.channel import Channel  # noqa: E402
from app.models.news import NEWS_KIND_SIGNAL, News  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.announcement import ANNOUNCEMENT_SOURCE, publish_announcement  # noqa: E402

PROJECT_ROOT = BACKEND_ROOT.parent


# ===========================================================================
# 迷你测试运行器
# ===========================================================================
class Runner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: List[Tuple[str, str]] = []

    def check(self, label: str, condition: bool, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            print(f"  ✅ {label}")
        else:
            self.failed.append((label, detail))
            print(f"  ❌ {label}" + (f"  ← {detail}" if detail else ""))
        return bool(condition)

    def eq(self, label: str, actual: Any, expected: Any) -> bool:
        return self.check(label, actual == expected, f"实际 {actual!r} ≠ 期望 {expected!r}")

    def section(self, title: str) -> None:
        print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


R = Runner()


# ===========================================================================
# 测试环境（真实应用 + 内存 SQLite + 假 Redis）
# ===========================================================================
async def _make_env():
    """建一套可用的测试环境：引擎 / 会话工厂 / 应用 / 客户端。"""
    import fakeredis.aioredis as fake_aioredis
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from app.api.deps import get_db
    from app.core import redis as redis_mod
    from app.core.database import Base
    from app.core.sqlite_compat import register_sqlite_type_hooks
    from app.main import app
    from app.services import market

    register_sqlite_type_hooks()

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async def _override_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db

    fake = fake_aioredis.FakeRedis(decode_responses=True)
    original_redis_client = redis_mod._redis_client
    original_market_get = market.get_redis_client
    redis_mod._redis_client = fake
    market.get_redis_client = lambda: fake  # type: ignore[assignment]

    return {
        "engine": engine,
        "maker": maker,
        "app": app,
        "fake": fake,
        "restore": lambda: (
            setattr(redis_mod, "_redis_client", original_redis_client),
            setattr(market, "get_redis_client", original_market_get),
        ),
    }


async def _seed_director(maker) -> int:
    """只造一个导演用户（频道走接口创建，避免手拼字段漏掉默认值）。

    ⚠️ `is_director` 是**只读属性**（由 role 派生），赋值会抛 AttributeError。
    必须像其它测试一样传 `role=UserRole.DIRECTOR`。
    """
    from app.core.security import hash_password
    from app.models.base import UserRole

    async with maker() as session:
        director = User(
            username=DIRECTOR_NAME,
            password_hash=hash_password(PASSWORD),
            role=UserRole.DIRECTOR,
            balance=100_000,
        )
        session.add(director)
        await session.flush()
        await session.commit()
        return director.id


async def _create_channel(client, headers: Dict[str, str]) -> int:
    """建一个 Mode C 频道并启动（走真实接口，字段与生产一致）。"""
    resp = await client.post(
        "/api/channel/create", json={"name": "公告落库验证频道", "mode": "C"}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    cid = int(resp.json()["id"])
    started = await client.post(
        "/api/director/start", json={"channel_id": cid}, headers=headers
    )
    assert started.status_code == 200, started.text
    return cid


DIRECTOR_NAME = "e2e_director_announce"
PASSWORD = "e2e_pass_114514"


async def _login(client, username: str, password: str) -> str:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


# ===========================================================================
# A 段：服务层真的写库
# ===========================================================================
async def section_a() -> None:
    R.section("A · 服务层 publish_announcement()：广播 + 落库")

    from httpx import ASGITransport, AsyncClient

    env = await _make_env()
    try:
        await _seed_director(env["maker"])

        # 捕获广播（替身 manager）
        captured: List[Dict[str, Any]] = []

        class _FakeManager:
            async def broadcast(self, channel_id, message):  # noqa: ANN001
                captured.append(message)
                return 1

        import app.services.broadcast as broadcast_mod

        original_manager = broadcast_mod.manager
        broadcast_mod.manager = _FakeManager()  # type: ignore[assignment]
        try:
            transport = ASGITransport(app=env["app"])
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                token = await _login(client, DIRECTOR_NAME, PASSWORD)
                channel_id = await _create_channel(client, {"Authorization": f"Bearer {token}"})

            async with env["maker"]() as session:
                delivered, ts = await publish_announcement(
                    session, channel_id=channel_id, content="A段-公告-001"
                )
                await session.commit()

            R.eq("A1 广播返回入队连接数", delivered, 1)
            # ⚠️ captured 里会混进建频道/启动产生的 channel_status 广播 ——
            #   必须**按类型筛选**（否则 captured[0] 不是公告，断言会错到别的消息上）
            ann = [m for m in captured if str(m.get("type")) == "announcement"]
            R.eq("A1 ★ 恰好广播了一条 announcement", len(ann), 1)
            R.check(
                "A1 广播载荷带 content",
                bool(ann) and ann[0]["data"].get("content") == "A段-公告-001",
                f"实际 {ann[0]['data'] if ann else '（无）'}",
            )

            async with env["maker"]() as session:
                rows = (await session.execute(select(News))).scalars().all()
                R.eq("A2 ★ 落库恰好 1 行", len(rows), 1)
                if rows:
                    row = rows[0]
                    R.eq("A3 content 一致", row.content, "A段-公告-001")
                    R.eq("A3 channel_id 一致", row.channel_id, channel_id)
                    R.eq("A3 ★ source = director（与前端 pushNews 对齐）", row.source, ANNOUNCEMENT_SOURCE)
                    R.eq("A3 ★ kind = signal（公告必须被看到，不能滚过去）", row.kind, NEWS_KIND_SIGNAL)
                    R.eq("A3 symbol 为空（公告不针对品种）", row.symbol, None)
                    R.eq("A3 ★ 库里的 ts 与广播那一帧完全一致", row.ts, ts)
        finally:
            broadcast_mod.manager = original_manager  # type: ignore[assignment]
    finally:
        env["restore"]()
        env["app"].dependency_overrides.clear()
        await env["fake"].aclose()
        await env["engine"].dispose()


# ===========================================================================
# B/C 段：接口层 + 玩家能拉到
# ===========================================================================
async def section_bc() -> None:
    R.section("B/C · 接口：POST /announce 后，玩家端 /channel/{id}/news 必须能看到")

    from httpx import ASGITransport, AsyncClient

    env = await _make_env()
    try:
        await _seed_director(env["maker"])

        captured: List[Dict[str, Any]] = []

        class _FakeManager:
            async def broadcast(self, channel_id, message):  # noqa: ANN001
                captured.append(message)
                return 1

        import app.services.broadcast as broadcast_mod

        original_manager = broadcast_mod.manager
        broadcast_mod.manager = _FakeManager()  # type: ignore[assignment]
        try:
            transport = ASGITransport(app=env["app"])
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                token = await _login(client, DIRECTOR_NAME, PASSWORD)
                headers = {"Authorization": f"Bearer {token}"}
                channel_id = await _create_channel(client, headers)

                resp = await client.post(
                    "/api/director/announce",
                    json={"channel_id": channel_id, "content": "B段-公告-002"},
                    headers=headers,
                )
                R.eq("B1 POST /announce 返回 200", resp.status_code, 200)
                body = resp.json()
                R.check("B2 响应仍带 ok / delivered（向后兼容）", body.get("ok") is True and "delivered" in (body.get("detail") or {}))
                R.eq(
                    "B3 广播确实发出",
                    len([m for m in captured if str(m.get("type")) == "announcement"]),
                    1,
                )

                news = await client.get(
                    f"/api/channel/{channel_id}/news", params={"limit": 20}, headers=headers
                )
                R.eq("C1 GET /news 返回 200", news.status_code, 200)
                items = news.json().get("items") or []
                contents = [str(i.get("content", "")) for i in items]
                R.check(
                    "C2 ★★ 新闻列表里**包含**这条公告（彩排就是这一步失败）",
                    "B段-公告-002" in contents,
                    f"实际内容：{contents}",
                )
                if items:
                    item = next((i for i in items if i.get("content") == "B段-公告-002"), None)
                    if item:
                        R.eq("C3 来源标记为 director", item.get("source"), "director")
                        R.eq("C3 分级为 signal", item.get("kind"), "signal")
        finally:
            broadcast_mod.manager = original_manager  # type: ignore[assignment]
    finally:
        env["restore"]()
        env["app"].dependency_overrides.clear()
        await env["fake"].aclose()
        await env["engine"].dispose()


# ===========================================================================
# D/E 段：源码接线（两条路径一致 + WS 必须提交）
# ===========================================================================
def _read(rel: str) -> str:
    path = PROJECT_ROOT / rel
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _strip_comments(text: str) -> str:
    """剥掉行注释与文档字符串/块注释。必须先剥：注释里必然写着被否定的旧说法。"""
    text = re.sub(r'"""(?:.|\n)*?"""', "", text)
    out = []
    for line in text.split("\n"):
        idx = line.find("#")
        out.append(line[:idx] if idx >= 0 else line)
    return "\n".join(out)


def _called_names(text: str) -> List[str]:
    """收集被调用的函数名（AST，比字符串匹配可靠）。"""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    names: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.append(func.id)
            elif isinstance(func, ast.Attribute):
                names.append(func.attr)
    return names


def section_de() -> None:
    R.section("D/E · 源码接线：两条发送路径共用一个函数；WS 路径必须显式提交")

    rest_src = _strip_comments(_read("backend/app/api/director.py"))
    ws_src = _strip_comments(_read("backend/app/ws/director.py"))
    svc_src = _strip_comments(_read("backend/app/services/announcement.py"))

    R.check(
        "D1 服务层导出 publish_announcement",
        "def publish_announcement" in svc_src,
    )
    R.check(
        "D1 服务层同时广播 + 写 News（不是只做一件）",
        "broadcast_announcement" in svc_src and "News(" in svc_src,
    )

    R.check(
        "D2 ★★ REST 端点调用的是 publish_announcement（不是直接 broadcast）",
        "publish_announcement" in _called_names(rest_src),
        f"REST 里是否还残留直连 broadcast_announcement：{'broadcast_announcement' in rest_src}",
    )
    R.check(
        "D3 ★★ WS 路径也调用同一个 publish_announcement（否则两条路行为不一致 → S8）",
        "publish_announcement" in _called_names(ws_src),
    )
    R.check(
        "D4 WS 路径不再直接调 broadcast_announcement",
        "broadcast_announcement" not in _called_names(ws_src),
    )

    R.check(
        "E1 ★ WS 路径在发布后**显式 commit**（ws_db 只在异常时回滚，从不提交）",
        "session.commit" in ws_src,
        "漏了就表现为「日志说公告已下发，库里什么都没有」",
    )
    R.check(
        "E2 服务层只 flush、不 commit（提交时机由调用方决定，保持两路各自的事务边界）",
        "session.flush" in svc_src and "session.commit" not in svc_src,
    )
    R.check(
        "E3 WS 接收循环签名带 session（不传就拿不到会话）",
        re.search(r"async def _director_receive_loop\(\s*[^)]*session", ws_src, re.S) is not None,
    )
    R.check(
        "E4 main 之外的调用点把 session 传进接收循环",
        "_director_receive_loop(websocket, user.id, channel_id, session)" in _strip_comments(
            _read("backend/app/ws/director.py")
        ),
    )


# ===========================================================================
def main() -> int:
    print("P1-5 · 导演公告「既广播也落库」独立验证")
    print(f"项目根：{PROJECT_ROOT}")
    section_de()          # 先做便宜的源码接线（不建库）
    asyncio.run(section_a())
    asyncio.run(section_bc())

    total = R.passed + len(R.failed)
    print(f"\n{'=' * 78}")
    if R.failed:
        print(f"❌ 结论：{R.passed}/{total} 项通过，{len(R.failed)} 项失败")
        for label, detail in R.failed:
            print(f"   · {label}" + (f"  ← {detail}" if detail else ""))
        return 1
    print(f"✅ 结论：{R.passed}/{total} 项全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
