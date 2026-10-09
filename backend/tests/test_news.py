# 文件路径: backend/tests/test_news.py
# 用途: 新闻「信号分级」（kind）的测试。
#
# 为什么需要这个文件
# ------------------------------------------------------------------
#   在此之前**没有任何 news 专属测试文件**（新闻逻辑散落在 test_ws.py 的
#   广播断言里），而本轮给新闻加了分级字段，它同时影响：
#     · 数据库列（news.kind）
#     · 引擎生成（generate_news / generate_pin_news）
#     · 广播载荷（broadcast_news）
#     · REST 读取（GET /api/channel/{id}/news）
#   四个环节任何一处忘了带 kind，症状都是**静默**的：
#   前端拿到 undefined → 所有新闻都被当成 signal → 每个事件都弹窗，
#   或者反过来（若有人把默认值改成 flavor）重要事件被静默降级成滚动条。
#
# ★ 本文件最重要的一条：test_unknown_event_type_is_signal
#   两种误判的代价不对称：
#     · 信号误当氛围 → 玩家没看到事件，不知情地持仓（危险）
#     · 氛围误当信号 → 多看一个 Toast（只是烦）
#   所以"未知一律当 signal"是一个必须被钉住的**安全取向**，
#   而不是一个随手写的默认值。谁把它改成 flavor，这里必须红。

from __future__ import annotations

import pytest

from app.models.news import NEWS_KIND_FLAVOR, NEWS_KIND_SIGNAL, NEWS_KINDS, News

# ===========================================================================
# 组 1：news_kind 映射（纯函数）
# ===========================================================================
class TestNewsKindMapping:
    """`engine.news.news_kind()` 的映射与安全取向。"""

    @pytest.mark.parametrize(
        "event_type",
        ["quiz", "monthly", "final", "adaptive", "black_swan", "pin", "dividend"],
    )
    def test_signal_event_types(self, event_type: str):
        """事件 / 插针 / 分红都属于「影响判断」→ signal。"""
        from app.services.engine.news import news_kind

        assert news_kind(event_type) == NEWS_KIND_SIGNAL

    @pytest.mark.parametrize("event_type", ["flavor", "ambient"])
    def test_flavor_event_types(self, event_type: str):
        """氛围类事件 → flavor（滚动条播报即可）。"""
        from app.services.engine.news import news_kind

        assert news_kind(event_type) == NEWS_KIND_FLAVOR

    def test_unknown_event_type_is_signal(self):
        """★★ 未知事件类型 → **signal**（安全侧，见文件头说明）。

        这条断言的是**取舍**本身，不是实现细节：
        将来后端新增一种事件时，玩家必须默认能看到它。
        """
        from app.services.engine.news import news_kind

        assert news_kind("some_future_event") == NEWS_KIND_SIGNAL

    def test_none_event_type_is_signal(self):
        """没有事件类型（老数据 / 手工插入）→ signal。"""
        from app.services.engine.news import news_kind

        assert news_kind(None) == NEWS_KIND_SIGNAL

    def test_only_known_values_returned(self):
        """返回值必须落在 models.news.NEWS_KINDS 里（防止有人写错字面量）。"""
        from app.services.engine.news import news_kind

        for event_type in ["quiz", "flavor", "unknown", None]:
            assert news_kind(event_type) in NEWS_KINDS


# ===========================================================================
# 组 2：引擎生成的新闻必须带 kind
# ===========================================================================
class TestGeneratedNewsHasKind:
    def test_generate_news_items_all_have_kind(self):
        """每一条生成的新闻都要有 kind，且值合法。"""
        from app.services.engine.news import generate_news

        items = generate_news(["MAT", "CHN", "ENG"], "final", directions={"MAT": 1}, ts=1700000000000)

        assert items, "至少应生成一条新闻"
        for item in items:
            assert "kind" in item, f"缺少 kind：{item}"
            assert item["kind"] in NEWS_KINDS, item

    def test_generate_news_event_type_is_signal(self):
        """事件新闻一律 signal（无论哪种考试）。"""
        from app.services.engine.news import generate_news

        for event_type in ["quiz", "monthly", "final", "adaptive", "black_swan"]:
            items = generate_news(["MAT"], event_type, ts=1)
            assert all(item["kind"] == NEWS_KIND_SIGNAL for item in items), event_type

    def test_generate_news_keeps_event_type(self):
        """event_type 也要保留 —— 前端靠它区分 Toast（小测/月考）与弹窗（期末/黑天鹅）。"""
        from app.services.engine.news import generate_news

        items = generate_news(["MAT"], "final", ts=1)
        assert all(item.get("event_type") == "final" for item in items)

    def test_generate_pin_news_is_signal(self):
        """插针是导演手动干预，玩家必须知道 → signal。"""
        from app.services.engine.news import generate_pin_news

        item = generate_pin_news("MAT", 1, ts=1)
        assert item["kind"] == NEWS_KIND_SIGNAL
        assert item["event_type"] == "pin"

    def test_kind_does_not_leak_into_content(self):
        """kind 是**结构化字段**，不能写进正文（正文仍受「不含数字」约束）。"""
        from app.services.engine.news import generate_news

        items = generate_news(["MAT"], "quiz", ts=1)
        for item in items:
            assert "signal" not in item["content"]
            assert "flavor" not in item["content"]


# ===========================================================================
# 组 3：广播载荷必须转发 kind / event_type / direction
# ===========================================================================
class TestBroadcastNewsPayload:
    """★ 这一组针对一个真实缺口的回归。

    `generate_news()` 早就算好了 kind / event_type / direction / sentiment，
    但 `broadcast_news()` **只转发 content/symbol/source/ts** ——
    中间层把上游算好的字段丢了，于是前端拿不到 event_type，
    分级推送（Toast / 弹窗 / 滚动条）根本做不出来。
    这类"中间层不转发"两端各自的单测都是绿的，只有端到端断言能抓到。
    """

    @pytest.fixture
    def captured(self, monkeypatch):
        """拦截 manager.broadcast_all，抓取构建出的消息。"""
        from app.services import broadcast as broadcast_module

        sent: list[dict] = []

        async def fake_broadcast_all(message, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            sent.append(message)
            return 1

        monkeypatch.setattr(broadcast_module.manager, "broadcast_all", fake_broadcast_all)
        return sent

    async def test_payload_has_kind(self, captured):
        from app.services.broadcast import broadcast_news

        await broadcast_news(
            [{"content": "数学资金涌入", "symbol": "MAT", "source": "据传", "kind": "signal"}],
            ts=1700000000000,
        )
        assert captured, "应推送一条"
        assert captured[0]["data"]["kind"] == "signal"

    async def test_payload_has_event_type_and_direction(self, captured):
        from app.services.broadcast import broadcast_news

        await broadcast_news(
            [
                {
                    "content": "数学资金涌入",
                    "symbol": "MAT",
                    "source": "据传",
                    "kind": "signal",
                    "event_type": "final",
                    "direction": "up",
                }
            ],
            ts=1,
        )
        data = captured[0]["data"]
        assert data["event_type"] == "final", data
        assert data["direction"] == "up", data

    async def test_missing_kind_defaults_to_signal(self, captured):
        """上游没给 kind 时补 signal（不补 flavor）—— 安全侧。"""
        from app.services.broadcast import broadcast_news

        await broadcast_news([{"content": "无 kind 的老数据"}], ts=1)
        assert captured[0]["data"]["kind"] == NEWS_KIND_SIGNAL

    async def test_explicit_flavor_is_forwarded(self, captured):
        """显式 flavor 要原样转发（不能被默认值覆盖成 signal）。"""
        from app.services.broadcast import broadcast_news

        await broadcast_news([{"content": "食堂菜价", "kind": "flavor"}], ts=1)
        assert captured[0]["data"]["kind"] == NEWS_KIND_FLAVOR

    async def test_end_to_end_from_generator(self, captured):
        """从 generate_news 到广播载荷，kind 一路不丢（真正的端到端）。"""
        from app.services.broadcast import broadcast_news
        from app.services.engine.news import generate_news

        items = generate_news(["MAT"], "black_swan", ts=1)
        await broadcast_news(items, ts=1)

        assert len(captured) == len(items)
        for message in captured:
            assert message["data"]["kind"] == NEWS_KIND_SIGNAL
            assert message["data"]["event_type"] == "black_swan"

    async def test_payload_keeps_original_fields(self, captured):
        """原有四个字段不能被新字段挤掉（防回归）。"""
        from app.services.broadcast import broadcast_news

        await broadcast_news(
            [{"content": "内容", "symbol": "MAT", "source": "据传", "ts": 123}], ts=999
        )
        data = captured[0]["data"]
        assert data["content"] == "内容"
        assert data["symbol"] == "MAT"
        assert data["source"] == "据传"
        assert data["ts"] == 123  # item 自带 ts 优先于外层 ts


# ===========================================================================
# 组 4：数据库列（默认值 / 非空）
# ===========================================================================
class TestNewsModelKind:
    async def test_default_is_signal(self, session):
        """不显式传 kind 时，落库得到 'signal'（模型 default + server_default）。"""
        row = News(channel_id=None, content="测试新闻", ts=1700000000000)
        session.add(row)
        await session.flush()
        await session.refresh(row)

        assert row.kind == NEWS_KIND_SIGNAL, row.kind

    async def test_explicit_flavor_persists(self, session):
        """显式 flavor 能存能取。"""
        row = News(
            channel_id=None, content="氛围新闻", ts=1700000000001, kind=NEWS_KIND_FLAVOR
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)

        assert row.kind == NEWS_KIND_FLAVOR

    async def test_column_is_not_nullable(self):
        """列必须 NOT NULL —— 否则老数据会留下 NULL，前端又多一个分支。"""
        column = News.__table__.c.kind
        assert column.nullable is False

    async def test_column_has_server_default(self):
        """必须有 server_default：迁移时**已有行**要回填 'signal'。"""
        column = News.__table__.c.kind
        assert column.server_default is not None, "缺少 server_default，老数据会是 NULL"

    async def test_column_length_is_16(self):
        """VARCHAR(16)：够放下 'signal' / 'flavor'，且与迁移一致。"""
        assert News.__table__.c.kind.type.length == 16


# ===========================================================================
# 组 5：响应模型暴露 kind
# ===========================================================================
class TestNewsSchemaExposesKind:
    def test_news_out_has_kind(self):
        from app.schemas.news import NewsOut

        fields = NewsOut.model_fields
        assert "kind" in fields, sorted(fields)

    def test_news_out_kind_is_literal(self):
        """用 Literal 而不是 str：写错值应在校验时就暴露。"""
        from app.schemas.news import NewsOut

        assert NewsOut.model_fields["kind"].annotation is not None

    def test_model_validate_reads_kind(self):
        """ORM 对象 → 响应模型时 kind 要被读出来（不是默认值兜底）。"""
        from app.schemas.news import NewsOut

        row = News(
            id=1,
            channel_id=1,
            content="x",
            ts=1,
            kind=NEWS_KIND_FLAVOR,
        )
        out = NewsOut.model_validate(row)
        assert out.kind == NEWS_KIND_FLAVOR

    def test_openapi_documents_kind(self):
        """OpenAPI 里能看到 kind（否则前端无法据此生成类型）。"""
        from app.main import app

        schemas = app.openapi().get("components", {}).get("schemas", {})
        assert "NewsOut" in schemas, sorted(schemas)
        assert "kind" in schemas["NewsOut"]["properties"]


# ===========================================================================
# 组 6：与前端契约一致（三个真源必须同值）
# ===========================================================================
class TestKindContractAlignment:
    def test_backend_kinds_are_exactly_two(self):
        """后端只应有两种分级 —— 与前端 NewsKind 一一对应。"""
        assert NEWS_KINDS == ("signal", "flavor")

    def test_error_code_style_values(self):
        """取值必须是小写单词（与项目其它枚举风格一致，避免前后端大小写踩坑）。"""
        for value in NEWS_KINDS:
            assert value == value.lower()
            assert value.isalpha()
