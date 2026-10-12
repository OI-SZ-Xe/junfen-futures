# 文件路径: backend/tests/test_api_symbols.py
# 用途: 品种接口（GET /api/symbols）的接口级测试。
#
# 测试策略
# ------------------------------------------------------------------
#   本接口**不碰数据库、不碰 Redis**（数据源是 engine/symbols.py 的内存常量），
#   但它仍走 client 夹具，目的是把「路由真的挂在 /api/symbols 上」「响应真的能
#   序列化成 JSON」「鉴权真的没被挂上去」这些**只有走完整 ASGI 栈才能验证**的事情测到。
#
# 【本文件最值得保留的两类断言】
#   1) 序列化契约：Finance 里最隐蔽的 bug 是「后端发字符串、前端当数字用」。
#      后端 schemas/common.py 明确把 Decimal 序列化为 JSON **数字**，
#      且 8.10 必须变成 8.1、0.0001 不能出现浮点尾巴。
#      这里直接对**原始响应文本**做正则断言 —— 比对 dict 更有力，
#      因为 dict 比较会掩盖「数字 vs 字符串」的差异（"8.1" != 8.1 能测出，
#      但 8.1000000000000001 与 8.1 在 float 层面相等，必须看原文）。
#   2) 与引擎真源逐条一致：接口是 engine/symbols.py 的**投影**，
#      一旦有人在这里另抄一份数值，本组测试会立刻失败。
#
# ⚠️ 为什么不用 services/engine 的 SYMBOLS 直接和响应比：
#    用 SYMBOLS 比是把「引擎内部结构」当成期望值，引擎结构一变测试就崩。
#    改为通过 get_* 查询函数取值 —— 那是引擎对外的承诺接口（设计文档 7.2）。

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Dict, List

import pytest

from app.services.engine.symbols import (
    CLASS_CODES,
    SUBJECT_AVERAGES,
    SUBJECT_CODES,
    get_all_symbols,
    get_initial,
    get_name,
    get_sigma,
    get_type,
)

#: 接口路径（main.py 会把 settings.API_PREFIX=/api 拼在前面）
ENDPOINT = "/api/symbols"

#: 响应里每条品种必须包含且**只包含**这 7 个字段
#: ★★ 【分数系统改造】5 → 7：新增 current_average / current_total
#:    （A33「只返回 5 个字段、刻意不下发均分」已**撤销** ——
#:      理由“均分可由 initial × 10 推出”在“分数会变”之后不再成立：
#:      推出的只是开局分，前端因此永远显示 81）
EXPECTED_FIELDS = {
    "code",
    "name",
    "type",
    "initial",
    "sigma",
    "current_average",
    "current_total",
}

#: 8 个科目的隐含均分（前端用它展示「均分 81 → 价格 8.10」）
EXPECTED_SUBJECT_AVERAGES: Dict[str, Decimal] = {
    "CHN": Decimal("80"),
    "MAT": Decimal("81"),
    "ENG": Decimal("85"),
    "POL": Decimal("41"),
    "HIS": Decimal("53.5"),
    "PHY": Decimal("55"),
    "CHE": Decimal("55"),
    "PE": Decimal("49"),
}

#: 3 个班级的**初始平均总分**（分数系统改造后接口会下发 current_total）
EXPECTED_CLASS_TOTALS: Dict[str, Decimal] = {
    "CLS1": Decimal("600"),
    "CLS5": Decimal("545"),
    "CLS8": Decimal("430"),
}


# ===========================================================================
# 工具
# ===========================================================================
def index_by_code(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """把品种列表按 code 建索引，便于按代码取期望值。"""
    return {item["code"]: item for item in items}


# ===========================================================================
# 组 1：基本返回
# ===========================================================================
class TestListSymbols:
    """验证目标：一次请求能拿到全部 11 个品种，且顺序、数量、结构稳定。"""

    async def test_returns_all_eleven(self, client):
        """返回 11 个品种（8 科目 + 3 班级）。"""
        resp = await client.get(ENDPOINT)
        assert resp.status_code == 200, resp.text

        body = resp.json()
        assert body["total"] == 11
        assert len(body["symbols"]) == 11

        types = [item["type"] for item in body["symbols"]]
        assert types.count("subject") == 8
        assert types.count("class") == 3

    async def test_order_is_subjects_then_classes(self, client):
        """顺序固定：8 个科目在前，3 个班级在后。

        前端按此顺序直接渲染行情列表，因此顺序是**契约的一部分**
        （若顺序漂移，列表会忽前忽后地跳，属于体验缺陷而非崩溃，容易被忽略）。
        """
        resp = await client.get(ENDPOINT)
        codes = [item["code"] for item in resp.json()["symbols"]]

        assert codes == get_all_symbols(), "接口顺序应与引擎声明顺序一致"
        assert codes[:8] == SUBJECT_CODES
        assert codes[8:] == CLASS_CODES

    async def test_matches_engine_source_of_truth(self, client):
        """每个字段都与 engine.symbols 的查询函数一致（不另抄数值）。"""
        resp = await client.get(ENDPOINT)

        for item in resp.json()["symbols"]:
            code = item["code"]
            assert item["name"] == get_name(code)
            assert item["type"] == get_type(code)
            assert item["initial"] == float(get_initial(code))
            assert item["sigma"] == float(get_sigma(code))

    async def test_known_values_pinned(self, client):
        """把几个已知数值钉死（防止整体错位但内部自洽的情况）。"""
        resp = await client.get(ENDPOINT)
        index = index_by_code(resp.json()["symbols"])

        # 数学：均分 81 → 价格 8.10
        assert index["MAT"]["name"] == "数学"
        assert index["MAT"]["initial"] == pytest.approx(8.1)
        assert index["MAT"]["sigma"] == pytest.approx(0.0005)

        # 体育虽是科目，但 sigma 明显更小（0.0001），这是设计文档的规定，不是笔误
        assert index["PE"]["type"] == "subject"
        assert index["PE"]["sigma"] == pytest.approx(0.0001)

        # 素养班是班级，价格 50.00（不是「均分÷10」那一套换算）
        assert index["CLS1"]["name"] == "素养班"
        assert index["CLS1"]["type"] == "class"
        assert index["CLS1"]["initial"] == pytest.approx(50.0)

    async def test_idempotent(self, client):
        """连续两次请求内容完全一致（无副作用、无随机性）。"""
        first = (await client.get(ENDPOINT)).json()
        second = (await client.get(ENDPOINT)).json()
        assert first == second

    async def test_total_matches_list_length(self, client):
        """total 必须等于列表长度（曾见过硬编码 total 与过滤后的列表不一致）。"""
        for params in ({}, {"type": "subject"}, {"type": "class"}):
            body = (await client.get(ENDPOINT, params=params)).json()
            assert body["total"] == len(body["symbols"])


# ===========================================================================
# 组 2：字段完整性
# ===========================================================================
class TestFields:
    """验证目标：7 个字段齐全、类型正确、不多不少。"""

    async def test_field_set_is_exact(self, client):
        """每条品种恰好含 7 个字段 —— 不多不少。

        多字段意味着我们把内部实现（如 cls_totals）泄露成了接口契约，
        以后想删都删不掉；少字段前端会拿不到数据。

        ★ 本用例的**例外**（2026-10-12）：current_average / current_total
          是**有意加进去**的、并已在 docs/08 里把旧裁定 A33 标为撤销。
          它们不是“内部实现泄露”，而是“玩家必须看到的当前分数”。
        """
        resp = await client.get(ENDPOINT)
        for item in resp.json()["symbols"]:
            assert set(item.keys()) == EXPECTED_FIELDS, item

    async def test_current_quantity_is_mutually_exclusive(self, client):
        """★★ 科目只给均分、班级只给总分（另一个必须为 None）。

        为什么不做成“一个字段两种含义”：均分（80）与总分（600）量纲不同，
        合并后前端无法判断该怎么格式化，也设不了阈值。
        """
        resp = await client.get(ENDPOINT)
        for item in resp.json()["symbols"]:
            if item["type"] == "subject":
                assert item["current_average"] is not None, item
                assert item["current_total"] is None, item
            else:
                assert item["current_total"] is not None, item
                assert item["current_average"] is None, item

    async def test_current_quantity_equals_initial_without_engine(self, client):
        """没有跑过调度器（没考试）时，当前分数 = 初始分数。

        ★ 这条保证「改造后的接口在“还没开始”时与改造前逐字一致」，
          也让“镜像为空就回退”这个设计有个可执行的契约。
        """
        resp = await client.get(ENDPOINT)
        for item in resp.json()["symbols"]:
            if item["type"] == "subject":
                expected = EXPECTED_SUBJECT_AVERAGES[item["code"]]
                assert item["current_average"] == pytest.approx(float(expected)), item
            else:
                assert item["current_total"] == pytest.approx(
                    float(EXPECTED_CLASS_TOTALS[item["code"]])
                ), item

    async def test_field_types(self, client):
        """code/name/type 是字符串，initial/sigma 是**数字**。"""
        resp = await client.get(ENDPOINT)
        for item in resp.json()["symbols"]:
            assert isinstance(item["code"], str)
            assert isinstance(item["name"], str)
            assert item["type"] in ("subject", "class")
            # ★ 关键：必须是数字，不能是 "8.1000" 这种字符串
            assert isinstance(item["initial"], (int, float)) and not isinstance(
                item["initial"], bool
            ), f"{item['code']} 的 initial 不是数字：{item['initial']!r}"
            assert isinstance(item["sigma"], (int, float)) and not isinstance(
                item["sigma"], bool
            ), f"{item['code']} 的 sigma 不是数字：{item['sigma']!r}"

    async def test_no_empty_names(self, client):
        """中文名不得为空（空名会让行情列表出现一排空白行）。"""
        resp = await client.get(ENDPOINT)
        for item in resp.json()["symbols"]:
            assert item["name"].strip(), f"{item['code']} 的 name 为空"

    async def test_no_password_or_internal_fields_leaked(self, client):
        """不应泄露任何内部字段（防御性断言，见 schemas/symbol.py 的说明）。

        ★ 已随 A33 撤销而调整：
          · 删掉 forbidden 里的 subject_averages / class_totals / implied_average
            —— 现在**应该**下发当前分数（但字段名是 current_average / current_total，
               用下划线风格与内部常量名明确区分）；
          · 保留对“真正内部的东西”的禁令（cls_totals 这种内部字典名、密码等）。
        """
        resp = await client.get(ENDPOINT)
        forbidden = {"cls_totals", "password", "password_hash", "SUBJECT_AVERAGES"}
        for item in resp.json()["symbols"]:
            assert not (set(item.keys()) & forbidden), item


# ===========================================================================
# 组 3：序列化契约（本项目最隐蔽的一类 bug）
# ===========================================================================
class TestSerialization:
    """验证目标：Decimal 序列化为 JSON 数字，且不出现浮点尾巴。

    为什么必须看**原始响应文本**：
      schemas/common.py 把 Decimal 序列化为 float。float 比较有容差，
      `8.100000000000001 == 8.1` 在某些写法下会「相等」，
      但真发出去的数字会让前端显示成 8.100000000000001。
      只有对文本做正则才能发现。
    """

    async def test_initial_has_no_float_tail(self, client):
        """8.10 必须序列化成 8.1，不能是 8.100000000000001。"""
        resp = await client.get(ENDPOINT)
        # MAT 的初始价是 Decimal("8.10")
        assert re.search(r'"initial":\s*8\.1(?=[,}])', resp.text), (
            "MAT 的 initial 出现了浮点尾巴或多余小数位："
            + (re.search(r'"initial":\s*[0-9.]+', resp.text) or ["(未匹配)"])[0]
        )

    async def test_sigma_has_no_float_tail(self, client):
        """0.0001 / 0.0005 这类小值不得出现二进制浮点尾巴。"""
        resp = await client.get(ENDPOINT)

        for expected in ("0.0001", "0.0002", "0.0005", "0.001"):
            pattern = r'"sigma":\s*' + re.escape(expected) + r'(?=[,}])'
            assert re.search(pattern, resp.text), (
                f"未找到干净的 sigma={expected}（出现了浮点尾巴？）"
            )

    async def test_values_are_json_numbers_not_strings(self, client):
        """原始文本里 initial 后面不能跟引号（即不能是字符串）。"""
        resp = await client.get(ENDPOINT)
        assert not re.search(r'"initial":\s*"', resp.text), "initial 被序列化成了字符串"
        assert not re.search(r'"sigma":\s*"', resp.text), "sigma 被序列化成了字符串"


# ===========================================================================
# 组 4：type 筛选
# ===========================================================================
class TestTypeFilter:
    """验证目标：?type= 筛选有效、保持顺序、非法值被拒。"""

    async def test_filter_subject(self, client):
        """?type=subject 只返回 8 个科目，且顺序不变。"""
        resp = await client.get(ENDPOINT, params={"type": "subject"})
        assert resp.status_code == 200

        body = resp.json()
        codes = [item["code"] for item in body["symbols"]]

        assert body["total"] == 8
        assert codes == SUBJECT_CODES
        assert all(item["type"] == "subject" for item in body["symbols"])

    async def test_filter_class(self, client):
        """?type=class 只返回 3 个班级，且顺序不变。"""
        resp = await client.get(ENDPOINT, params={"type": "class"})
        assert resp.status_code == 200

        body = resp.json()
        codes = [item["code"] for item in body["symbols"]]

        assert body["total"] == 3
        assert codes == CLASS_CODES
        assert all(item["type"] == "class" for item in body["symbols"])

    async def test_filter_echoed_in_response(self, client):
        """回显筛选条件；未筛选时为 null（前端可据此判断是否已过滤）。"""
        filtered = (await client.get(ENDPOINT, params={"type": "class"})).json()
        assert filtered["type"] == "class"

        unfiltered = (await client.get(ENDPOINT)).json()
        assert unfiltered["type"] is None

    async def test_filtered_items_are_subset_of_all(self, client):
        """筛选结果必须是全量结果的子集（防止筛选逻辑漏掉或编造品种）。"""
        everything = index_by_code((await client.get(ENDPOINT)).json()["symbols"])

        for type_value in ("subject", "class"):
            resp = await client.get(ENDPOINT, params={"type": type_value})
            for item in resp.json()["symbols"]:
                assert item == everything[item["code"]]

    @pytest.mark.parametrize("bad_value", ["foo", "SUBJECT", "subjects", "1", "科目"])
    async def test_invalid_type_rejected(self, client, bad_value):
        """非法 type 返回 422（由 FastAPI 依据 Literal 类型拦截）。

        ⚠️ 特别包含 "SUBJECT"（大写）与 "科目"：
           前者证明**大小写敏感**（不做模糊匹配，避免出现「大小写都能过但返回不同结果」
           这种难查行为），后者证明不接受中文别名（前端要传就传契约里的值）。
        """
        resp = await client.get(ENDPOINT, params={"type": bad_value})
        assert resp.status_code == 422, f"type={bad_value!r} 应被拒绝，实际 {resp.status_code}"

    async def test_empty_type_is_rejected(self, client):
        """?type=（空串）会被当作未筛选还是非法值？

        当前行为：**422**。把它写进测试是为了把行为**固定下来**而不是碰运气。
        （该用例名原本写成 test_empty_type_treated_as_unfiltered，
         与实际断言的 422 矛盾 —— 名不副实的测试比没有测试更坑，已改名。）

        对前端的实际约束：从下拉框取值时，空选项应**直接不传该参数**，
        而不是传空串（传空串会 422 把整个品种列表拉取搞挂）。
        """
        resp = await client.get(ENDPOINT, params={"type": ""})
        assert resp.status_code == 422


# ===========================================================================
# 组 5：公开性（无认证）
# ===========================================================================
class TestPublicAccess:
    """验证目标：不加认证依赖，且不因令牌无效而失败。

    为什么重要：前端在**登录页**就要显示品种名。若这个接口要求认证，
    「未登录 → 拿不到品种 → 登录页显示不了品种」就自相矛盾了。
    另一面：客户端的旧令牌过期后不应影响这个纯静态接口
    —— 若给它挂了 OptionalUser，一个过期令牌反而会让品种表拉取失败。
    """

    async def test_no_auth_header_required(self, client):
        """完全不带 Authorization 也是 200。"""
        resp = await client.get(ENDPOINT)
        assert resp.status_code == 200

    async def test_garbage_token_still_works(self, client):
        """带一个**无效令牌**也不应失败（不解析令牌）。"""
        resp = await client.get(
            ENDPOINT, headers={"Authorization": "Bearer not-a-real-token"}
        )
        assert resp.status_code == 200, resp.text

    async def test_not_affected_by_authorization_header(self, client):
        """带不带令牌，返回内容必须完全一致。"""
        without = (await client.get(ENDPOINT)).json()
        with_garbage = (
            await client.get(ENDPOINT, headers={"Authorization": "Bearer x.y.z"})
        ).json()
        assert without == with_garbage

    async def test_works_before_any_user_exists(self, client):
        """库里一个用户都没有时也能用（证明确实不碰数据库）。"""
        resp = await client.get(ENDPOINT)
        assert resp.status_code == 200
        assert resp.json()["total"] == 11


# ===========================================================================
# 组 6：数据不变量（与业务规则一致）
# ===========================================================================
class TestInvariants:
    """验证目标：接口暴露的数据满足设计文档里的不变量。"""

    async def test_subject_price_equals_average_div_ten(self, client):
        """科目**初始**价格 = **初始**均分 ÷ 10（设计文档 5.1）。

        ★ 口径说明（分数系统改造后，很重要）：
          本用例断言的是 `initial == 初始均分 ÷ 10`（静态不变量，导入期也自检）。
          运行期的**当前**价格是锚定式：`当前均分 ÷ 10 × (1 + 噪声)`，
          因此**不再等于**“当前均分 ÷ 10” —— 那是有意的（见 docs/08 A215），
          否则分数就变成价格的复读机，“分数不动、价格抖动”就无从谈起。
        """
        resp = await client.get(ENDPOINT, params={"type": "subject"})
        index = index_by_code(resp.json()["symbols"])

        for code, average in EXPECTED_SUBJECT_AVERAGES.items():
            assert index[code]["initial"] == pytest.approx(float(average / Decimal("10")))
            # 与引擎登记的初始均分也对一遍
            assert average == SUBJECT_AVERAGES[code]
            # ★ 接口下发的“当前均分”在未跑过调度器时 = 初始均分
            assert index[code]["current_average"] == pytest.approx(float(average))

    async def test_class_price_is_not_average_div_ten(self, client):
        """班级价格**不**遵循「均分÷10」（决策 #6）。

        素养班均价 600、价格 50.00（600÷10=60 ≠ 50）。
        这条断言的正向价值是：如果将来有人「顺手统一」成除以 10，
        测试会立刻拦住 —— 那是把班级当科目处理，属于规则性错误。
        """
        resp = await client.get(ENDPOINT, params={"type": "class"})
        index = index_by_code(resp.json()["symbols"])

        assert index["CLS1"]["initial"] == pytest.approx(50.0)
        assert index["CLS5"]["initial"] == pytest.approx(25.0)
        assert index["CLS8"]["initial"] == pytest.approx(10.0)

    async def test_all_prices_and_sigmas_positive(self, client):
        """价格与 sigma 必须为正 —— 前端要用 sigma 展示「波动率」，
        为 0 会让显示成「无波动」，为负则完全没有意义。"""
        resp = await client.get(ENDPOINT)
        for item in resp.json()["symbols"]:
            assert item["initial"] > 0, item
            assert item["sigma"] > 0, item

    async def test_codes_are_unique(self, client):
        """品种代码唯一（重复会让前端的 code → 名称映射错乱）。"""
        resp = await client.get(ENDPOINT)
        codes = [item["code"] for item in resp.json()["symbols"]]
        assert len(codes) == len(set(codes))

    async def test_names_are_unique(self, client):
        """中文名也唯一（行情列表里出现两个「物理」会让人无法区分）。"""
        resp = await client.get(ENDPOINT)
        names = [item["name"] for item in resp.json()["symbols"]]
        assert len(names) == len(set(names))

    async def test_dividend_symbols_are_class_plus_pe(self, client):
        """吃分红的品种 = 3 个班级 + 体育（文字版 5.7 / 9.2）。

        这条不是接口本身的行为，而是「接口数据足以支撑前端标注吃息品种」
        的验证：前端要用它给班级与体育打「息」标记。
        八个科目**不吃**分红，体育作为科目却吃 —— 是文档单独规定的。
        """
        resp = await client.get(ENDPOINT)
        index = index_by_code(resp.json()["symbols"])

        # 前端 constants.ts 里的吃息清单就靠这些 code 匹配
        for code in ("CLS1", "CLS5", "CLS8", "PE"):
            assert code in index, f"吃息品种 {code} 不在接口返回里"

        assert index["PE"]["type"] == "subject"  # 体育是科目，但吃息
        assert index["MAT"]["type"] == "subject"  # 普通科目不吃息


# ===========================================================================
# 组 7：路由装配
# ===========================================================================
class TestRouteWiring:
    """验证目标：路由确实注册进 OpenAPI，路径与 main.py 的前缀拼接正确。"""

    def test_route_registered_in_openapi(self):
        """GET /api/symbols 必须出现在 OpenAPI 路径表里。

        ⚠️ 用 app.openapi() 而不是遍历 app.routes：
           本项目用 FastAPI 的惰性 _IncludedRouter 汇总路由，
           直接递归展开 app.routes 会丢掉 include_router 的 prefix
           （上一轮做 admin 时踩过这个坑，见 docs/08 的 A12）。
        """
        from app.main import app

        paths = app.openapi().get("paths", {})
        assert "/api/symbols" in paths, sorted(paths.keys())
        assert "get" in paths["/api/symbols"]

    def test_response_schema_exposed(self):
        """响应模型里有 SymbolListResponse（前端可据此生成类型）。"""
        from app.main import app

        schemas = app.openapi().get("components", {}).get("schemas", {})
        assert "SymbolListResponse" in schemas
        assert "SymbolOut" in schemas

        props = schemas["SymbolListResponse"]["properties"]
        assert set(props.keys()) >= {"symbols", "total", "type"}

    def test_type_query_documented(self):
        """?type= 参数出现在 OpenAPI 里（前端依据它生成下拉框选项）。"""
        from app.main import app

        operation = app.openapi()["paths"]["/api/symbols"]["get"]
        param_names = {p["name"] for p in operation.get("parameters", [])}
        assert "type" in param_names, param_names
