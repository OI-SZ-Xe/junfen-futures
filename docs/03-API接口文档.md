# 03 · API 接口文档

> **本文档由代码自动生成 —— 请查看数据源，不要在这里手写内容。**
>
> 数据源：
> - **路由定义（权威）**：`backend/app/api/*.py`（FastAPI 路由 + Pydantic 响应模型）
> - **运行时 OpenAPI**：由 FastAPI 在启动时从路由与 schema **自动生成**，无独立维护的接口清单
> - **路由注册**：`backend/app/api/router.py`（唯一汇总入口）

---

## ⚠️ 关于「自动生成」的诚实说明（请先读这段）

好消息是：**接口文档确实真的可以自动生成** —— FastAPI 从路由函数签名
与 Pydantic 模型直接产出 OpenAPI，不需要额外维护一份。

对齐一下两件事，避免误会：

| | 现状 |
|:--|:--|
| **对外的接口文档可自动生成** | ✅ 是。FastAPI 自带，见下方第一节（`/docs` 与 `/openapi.json`） |
| **本文档（`.md`）由脚本生成** | ❌ **不是**。没有生成 Markdown 的脚本；本文档是**占位**，指向真正的数据源 |

> ⚠️ 这与 `docs/09` **S1** 要防的是同一类问题：
> 「宣称自动生成、实际没有生成机制」。所以这里如实写明：
> **要看接口文档请打开 `/docs`，不是读这个文件。**
> 若将来要导出成 Markdown 存档，请补 `scripts/gen_api_docs.py` 并接进 CI。

---

## 一、怎么看接口文档（**推荐 / 唯一权威**）

### 方式 1：Swagger UI（可交互，能直接发请求）

```bash
cd backend
uvicorn app.main:app --reload
```

打开 → **http://localhost:8000/docs**

- 每个接口有：中文 `summary` / `description`、请求体 schema、响应 schema、错误码
- 点 **Try it out** 可以直接调（需要令牌的接口先点右上角 **Authorize** 填 Bearer）

### 方式 2：ReDoc（长文档排版，适合通读）

**http://localhost:8000/redoc**

### 方式 3：原始 OpenAPI JSON（给工具链/代码生成用）

```bash
curl -s http://localhost:8000/openapi.json | python -m json.tool | head -50

# 存成文件
curl -s http://localhost:8000/openapi.json > openapi.json
```

### 方式 4：不起服务也能导出（离线，用于 CI 或对比）

```bash
cd backend
python -c "
import json
from app.main import app
print(json.dumps(app.openapi(), ensure_ascii=False, indent=2))
" > openapi.json
```

### 方式 5：只看路径清单（快速概览）

```bash
cd backend
python -c "
from app.main import app
for path, ops in sorted(app.openapi()['paths'].items()):
    methods = ','.join(m.upper() for m in ops if m in ('get','post','put','patch','delete'))
    print(f'{methods:22} {path}')
"
```

---

## 二、当前规模（可自校验）
| 项 | 数量 |
|:--|:--|
| REST 路径 | **63** |
| REST 操作（路径 × 方法） | **63**（当前无同路径多方法） |
| OpenAPI schema | **125** |
| 全局前缀 | `settings.API_PREFIX`（默认 **`/api`**）|
| 分页上限 | `MAX_PAGE_LIMIT = 200` |
| 默认每页 | `DEFAULT_PAGE_LIMIT = 50` |

> ⚠️ 上面三个数字会随代码变化。**以 `/openapi.json` 为准**，不要照抄本节。
> **本轮实测口径（2026-10-14，行情熔断）：`paths = 65 / ops = 65 / schemas = 125`。**
>
> ⚠️ 与上一轮相比：`paths` / `ops` 各 +2（新增两个解锁端点）、`schemas` +4
> （`AdminUnlockRequest` / `AdminUnlockResponse` / `DirectorUnlockRequest` / `DirectorUnlockResponse`）。
> 加上上一轮的 P25 与分数系统，累计从 `58/58/113`（旧数据）长到 `65/65/125`。
>
> ★ 检查清单里那条“**加字段不改变 paths/schemas 数量**”依然成立 ——
> 本轮 `tick.locked` 与 `SYMBOL_LOCKED` 错误码都**不**改变这三个数字。
> 想把“字段是否真的下发”验清楚，只能**真调一次**（见 `docs/09` 坑 17）。
> +3 路径 / +3 操作 / +8 schema，对应本节表尾新增的三个端点。
>
> 与 2026-10-12 那次相比：**路径数没变**，变了的是两个**响应模型的字段**
> （`/api/achievement/list` 与 `/api/achievement/unlocked` 各多一个 `condition_text`）——
> ⚠️ 这是个值得记住的事实：**加字段不增加 `paths` 也不增加 `schemas` 数量**，
> 所以「用规模数字没变」来证明「接口没改」是错的（`docs/09` S1 的同一类陷阱：
> 拿一个不会变的指标当证据）。要证明字段级契约，请直接看 `/openapi.json` 的对应 schema。
>
> 更早一轮（2026-10-11）新增的两个端点是：
> `GET /api/channel/{id}/my_account`（我在该频道的账户）与
> `GET /api/channel/{id}/leaderboard`（频道榜），见 `docs/08` 第四十一节。
>
> 🆕 **2026-10-12（分数系统改造）**：`paths` / `ops` / `schemas` **三个数字都没变**
> —— 变的只是 `/api/symbols` 响应模型**多了两个字段**（`current_average` / `current_total`）。
> 也就是说：本轮推翻了 A33（一条明确的接口契约裁定），而规模数字**完全看不出来**。
> → 再次印证上面那句提醒：**要证明“接口契约变了”，必须看 `/openapi.json` 的 schema，
>   不能看规模数字。**

**模块一览**（`app/api/`，按 `router.py` 的注册顺序）：

| 模块 | 前缀 | 认证 | 说明 |
|:--|:--|:--|:--|
| `symbols.py` | `/symbols` | 公开 | 品种表（11 个）+ **当前均分/总分** |
| `market.py` | `/market` | 公开 | K 线历史 |
| `auth.py` | `/auth` | 混合 | 注册/登录/刷新/登出/me/**改密码** |
| `account.py` | `/account` | 需登录 | 账号重置（重新开始） |
| `trade.py` | `/trade` | 需登录 | 下单/平仓/订单/交易规则 |
| `position.py` | `/position` | 需登录 | 持仓/结算单 |
| `loan.py` | `/loan` | 需登录 | 借款/还款/状态 |
| `leaderboard.py` | `/leaderboard` | **可选** | 资金榜/盈利榜（未登录也能看）；**另带 `/channel` 前缀的频道榜** |
| `achievement.py` | `/achievement` | 需登录 | 成就列表/已解锁（均带 `condition_text`；**不下发原始 `trigger`**） |
| `dividend.py` | `/dividend` | 需登录 | 分红规则/我的分红/倒计时 |
| `channel.py` | `/channel` | 需登录 | 频道创建/加入/详情/玩家/新闻/**我的频道账户** |
| `director.py` | `/director` | **导演** | 频道状态/改价/插针/事件/强平/改资金/公告/踢人/日志 |
| `admin.py` | `/admin` | **超管** | 导演审批/用户封禁/审计日志/频道总览/手动触发全局事件/**删用户·改余额·批量清理** |

**WebSocket 端点不在本文档范围**（OpenAPI 不描述 WebSocket）→ 见 `docs/04-WebSocket协议.md`。

---

## 三、几条必须知道的接口约定

以下是从代码里**容易看漏**的横切约定（其余以 `/docs` 为准）：

| # | 约定 | 依据 |
|:-:|:--|:--|
| 1 | **错误响应形状统一** | `core/exceptions.py`：`{code, message, detail, request_id}`。**前端按 `code` 分支，不要依赖 `message` 文案** |
| 2 | **422 与 400 的分工** | pydantic 校验失败 → **422**（含字段定位，前端能标在输入框上）；服务层业务校验 → **400 + VALIDATION_ERROR** |
| 3 | **401 与 403 的分工** | 401 = 没有/无效令牌；403 = 已登录但权限不足（`FORBIDDEN`）。⚠️ **改密码的旧密码错误也是 403**（`INVALID_PASSWORD`），因为它发生在已登录状态下的一次确认，用 401 会让人误以为令牌过期 |
| 4 | **503 = 依赖降级，不是 bug** | DB/Redis 不可用时接口快速失败返回 `DATABASE_UNAVAILABLE`（有熔断，不会挂住请求）。前端对 503 显示「服务暂不可用」 |
| 5 | **写操作的路由负责 `commit`** | 服务层只 `flush`（决策 T5）。读接口无需 commit |
| 6 | **「登录可选」只有排行榜** | `OptionalUser` —— 校园大屏/旁观场景要能直接看榜。其余需登录的接口一律 `CurrentUser` |
| 7 | **路径匹配顺序有坑** | `/{position_id}` 必须注册在 `/settlements` **之后**，否则 `"settlements"` 会被当成 id 解析（见 `api/position.py` 文件头） |
| 8 | **分页返回 `has_more`** | 不返回总页数（避免额外 count 查询）；列表按 `id` 兜底排序保证翻页不重不漏 |
| 9 | ★ **频道资金独立（`channel_id` 参数）** | 改造后 Mode A 与频道是**两套并行钱包**（`users.balance` / `channel_accounts.balance`）。以下接口接受可选**查询参数** `channel_id`：`/api/trade/rules`、`/api/trade/close-all`、`/api/position/list`、`/api/loan/{borrow,repay,status}`。
     · **不传 = Mode A（大厅）**，行为与改造前逐字一致；
     · **传 = 该频道**（余额/持仓/负债全部只看那个钱包）；
     · **不传而人在频道里**，会拿到大厅的数字（合法但无关）—— 所以前端在频道页**必须传**；
     · `/api/loan/*` 传非空值 → **400 `LOAN_NOT_AVAILABLE_IN_CHANNEL`**（D1：频道内不支持贷款）；
     · 频道域的 `total_debt` 恒为 `0`。依据：`docs/08` 第四十一节 |
| 10 | ★ **下单的域在 `请求体` 里，不在查询参数** | `/api/trade/order` 用 body 的 `channel_id`（与上一条的查询参数形态**不一致**，是本项目的既有形态）。⚠️ 漏传 → 后端按 Mode A 处理 → **仓位落在大厅、钱从大厅钱包扣**，而前端可能正在展示频道行情 —— **不报任何错**。`/api/trade/close` 不用传（它从 `position_id` 反推域）。依据：`docs/08` A174 |
| 11 | **时间一律 naive UTC** | 前端负责转本地。**审计日志的时间筛选是闭区间**（含首尾），且前端须传 `toISOString()` |
| 12 | **金额是 JSON 数字**（不是字符串） | `Money` 类型别名，避免前端做算术时变成字符串拼接 |
| 13 | **`liquidation` 类接口需二次密码** | `director.py` 的强平/改资金要求请求体带 `confirm_password`；**没有独立的「验证密码」接口**（那会变成离线爆破的预言机，见 `docs/08` A65） |
| 14 | ★ **成就条件是「翻译好的成品文案」，不是原始 `trigger`** | `/api/achievement/list` 与 `/unlocked` 每个条目带 `condition_text`（中文一句话，如「第一次爆仓时解锁」），由后端 `services/achievement_condition.py` 从 `trigger` 翻译而来。<br>· **原始 `trigger` 永不下发** —— 它是判定数据，下发了会剧透且容易让前端自己算（那就成了第二套规则）；<br>· 前端**只展示、不推导**：任何「根据 code 猜条件」的写法都算缺陷；<br>· `condition_text` 为 `null` 只有一种含义：**未解锁的隐藏成就**（前端显示 `???`）。<br>· 脏数据 / 未知 `type` 时后端兜底返回「达成特定条件」（**不 500**）。依据：`docs/08` A211（**撤销** A58） |
| 15 | ★ **品种的“分数”是当前值，不是常量** | `GET /api/symbols` 每条带：<br>· `current_average`（**科目**当前均分，班级为 `null`）<br>· `current_total`（**班级**当前平均总分，科目为 `null`）<br>两者**互斥且都用 Optional**（均分 80 / 总分 600 量纲不同，合并成一个字段前端无法格式化）。<br>· **必须由后端下发**：前端自己算 `initial × 10` 得到的是**开局分**，考试后不会变（本轮修的就是这个 bug）；<br>· 实时更新看 **WebSocket `tick` / `snapshot` 的 `averages`**（键集与 `prices` 对齐，同一时刻与接口值一致）；<br>· 未跑过调度器（未考试）时 = 初始值（镜像为空 → 回退），因此**与改造前逐字一致**。<br>· 依据：`docs/08` A215/A217（**撤销** A33） —— ⚠️ 该裁定曾被写进 `test_api_symbols` 的 `forbidden` 集，已同步移除 |
| 21 | ★ **行情熔断（单品种熔断）** | `POST /api/director/unlock/{symbol}`（导演，仅**自己频道**）、`POST /api/admin/unlock/{symbol}`（超管，全局 + 所有频道）。<br>· 当某品种**滚动 5 分钟**内涨跌幅绝对值 ≥ 15% 时自动熔断，锁 **300 秒**；<br>· ⚠️ 期间**只有开仓被拒**（`400 SYMBOL_LOCKED`）—— **平仓完全不受影响**（久留美精神：该爆的仓照样爆）；<br>· ★★ **价格不冻结、也不缩小波动**（2026-10-14 拍板，`docs/08` A266）：锁定期间 
  `tick` 照常推进，`tick` 载荷里的 `prices` 每帧都变。⇒ **前端不要在锁定时把价格“定住”或停掉 K 线**；<br>· ⚠️ **限价单挂单也会被拒**（否则可“锁前挂单、解锁后集中成交”绕过）；<br>· ⚠️ 已挂着的限价单在锁定期内**不成交、也不被撤销**（保持 pending，等解锁或 3 分钟到期）——<br>  这与 P4（余额不足 → 撤单）**刻意不同**：P4 是永久不可成交，熔断是临时的；<br>· ★★ **锁是按「行情域」的**：大厅 / 每个频道各一套。**频道 3 的插针不会锁住大厅**（反之亦然）；<br>· ★★ **所有 WS 帧都按域投递**（A262/A263）：`channel_id = 0` 的行情/熔断帧**只发给大厅连接**，
  `channel_id = N` 的只发给频道 N。客户端应**再按信封 `channel_id` 校验一次**（缺字段时放行）；<br>· 前端两条通道：`tick.locked`（每帧携带剩余秒数，用于状态对齐）与 `circuit_breaker`（仅变更时，用于立即生效）；<br>· 触发会产生一条新闻（`source='exchange'`、`kind='signal'`）并**落库**（刷新后仍能看到）；<br>· 依据：`docs/08` A251~A259 / **A266** / **A262~A263** |
| 22 | ★ **`tick` / `snapshot` 载荷新增 `locked` 字段** | `locked: {品种: 剩余秒数}`，**每帧都带**（无锁定时是 `{}`，不是省略）。<br>· 为什么是完整状态而不是增量：客户端中途刷新/重连靠它对齐；<br>· ⚠️ 旧后端不带该字段（`undefined`）时前端**保留**本地值；带 `{}` 时**清空**（= 解锁）；<br>· 依据：`docs/08` A256 |
| 20 | ★ **分数有上限（弹性天花板），且分数的涨跌不再只朝一个方向** | 2026-10-13 新增。**上限本身不经过接口**（前端不需要知道上限就能正确显示分数），但有五条行为变化必须知道：<br>· **上限**：科目 = 满分（语文 120 / 数学 100 / …/ 体育 50）；**三个班都是 630**（= 8 科满分之和）<br>  ⚠️ 2026-10-13 最终确认把班级上限从“初始总分”改成 **630** → 三个班初始（600/545/430）**都低于上限** → **总分可以涨**；<br>· ★ 接近上限（≥90%）后涨幅衰减，**到顶后再遇正向考试会把它“推下来一点”**（不是到顶就停；触发条件包含“恰好等于上限”）；<br>· ★ **体育是例外：不软化**（涨到 50 才回落，且回落幅度上限只有 1%，其他科目 2%）；<br>· ★ **平行班总分含政治加成**：平行班政治分 = `min(政治均分 + 4, 50)`。表现：政治一涨，**平行班总分与价格会跟着上浮**（最多 +5）；素养班/差班不受影响；<br>· ⚠️ 存量超限数据用 `scripts/clamp_scores.py` 修正，**必须先停后端**（分数有两份：Redis 一份、后端进程内存一份），否则界面仍显示旧值且**不报错**；<br>· ⚠️ 分数被夹紧后**价格会跳变**（价格 = 初始价 × 总分 ÷ 初始总分）：素养班总分 731.1 → 630 时，价格从约 **60.93 落到 52.50**；<br>· 依据：`docs/08` A237~A250 |
| 16 | ★ **`POST /api/director/announce` 是有副作用的（会写新闻表）** | 2026-10-12 修 P1-5 后：公告**既广播又落库**（`news` 表，`source='director'`、`kind='signal'`）。<br>· **响应形状不变**（仍是 `{ok, action, channel_id, detail:{content, delivered}, message}`），因此对前端**向后兼容**；<br>· 但副作用变了：以前“只广播” → 现在玩家刷新/重进频道后能从 `GET /api/channel/{id}/news` 拉到；<br>· ⚠️ **WS 路径 `{"type":"announce"}` 也不再是“无副作用”**（它走同一个函数），
且该路径**必须显式 `session.commit()`**（`ws_db()` 只在异常时回滚、从不提交）；<br>· 依据：`docs/08` A223 |
| 17 | ★ **用户销毁类接口是「硬删 + 显式级联」，且删除的后果可枚举** | `DELETE /api/admin/users/{id}`（单删）与 `POST /api/admin/users/bulk-delete`（批量）：<br>· **会删**：`positions` / `orders` / `trades` / `settlements` / `loans` / `channel_accounts` / `channel_members` / `user_achievements`（DDL 里写 `ON DELETE CASCADE` 的全部）；<br>· **会保留**：`channels`（只把 `director_id` 置空）、`director_logs` / `director_applications`（`SET NULL`，历史不可篡改）、**`audit_logs`（无外键，删用户也不会动它）**；<br>· ⚠️ **不靠数据库的 CASCADE 自动发生**：开发/测试环境是 SQLite，而 SQLite 默认 `PRAGMA foreign_keys = OFF`（本仓库没有任何地方打开它），所以服务层会**按 metadata 里的外键规则显式执行**同样的删除/置空。在 PostgreSQL 上这些语句幂等无害；<br>· ⚠️ **`confirm_username` 走请求体**（DELETE 也带 body，本项目后端直连，可接受；上 CDN 前要评估反代是否透传 DELETE body）；`force=true` 走**查询参数**；<br>· 响应里的 `purged` 用 key 区分两种效果：`"positions": 3`（真删 3 行）vs `"channels(director_id->NULL)": 1`（**没删行**，只置空）；<br>· 依据：`docs/08` A231/A232 |
| 18 | ★ **`POST /api/admin/users/{id}/balance` 的三种 mode 不可合并** | `set`（设为）/ `add`（加）/ `subtract`（减），`amount` **非负**（`set` 允许 0 = 清零；`add`/`subtract` 的 0 会 422）。<br>· `subtract` **可以扣成负数**（= 资不抵债，合法状态；钱包层刻意允许）；<br>· ⚠️ **只改大厅钱包 `users.balance`**，不碰 `channel_accounts`；响应里的 `channel_balances` 把那些钱列出来（不说的话会被误以为“没改成功”）；<br>· 错误码：密码错 → **403 `INVALID_PASSWORD`**（不是 FORBIDDEN —— 前端要聚焦密码框，而不是当成无权限）；<br>· 依据：`docs/08` A233 |
| 23 | ★★ **WebSocket 广播是「按域」的：行情/熔断帧只发给同一个域** | 2026-10-13 修复（`docs/08` A260~A264）。<br>· **行情帧（`tick` / `snapshot`）与 `circuit_breaker`**：`channel_id = 0` 的只发给**大厅连接**（room 0），`channel_id = N` 的只发给**频道 N**；<br>  ⚠️ 修复前用的是 `manager.broadcast_all()`（发给**所有房间**），导致**频道玩家同时收到两套价** → 界面价格每 500ms 在插针价与大厅椅定价之间来回跳（实测 6.48 ↔ 8.10）、K 线变锯齿、持仓浮盈亏抽动；<br>· ★★ **客户端必须按信封的 `channel_id` 判定**（一条连接只认自己的域）——后端已修，前端仍保留这层防御；缺字段时**放行（fail-open）**，丢帧比多画一帧严重得多；<br>· ⚠️ **`news` / `event` 仍为 `broadcast_all`**（本轮刻意不改）：`channel_id=0` 的全局新闻/事件仍会发到频道连接，前端频道新闻流也确实在收（“该不该这样”是另一个待定的设计问题）。<br>· 依据：`docs/08` A262 / A263 |
| 19 | ★ **批量删除有单次上限（可配置）** | `POST /api/admin/users/bulk-delete`：<br>· 上限来自 **`settings.BULK_DELETE_MAX`**（默认 **200**），前端**不写死**，由响应字段 `limit` 下发；<br>· **预览不受限**（只读），但会回 `exceeds_limit` —— 界面据此在按下删除**之前**就提醒；<br>· 真删超限 → **400 `BULK_DELETE_LIMIT_EXCEEDED`**，detail 带 `matched` / `limit`，文案是「**请缩小前缀范围**」；<br>· 边界是 **`>` 而不是 `>=`**：命中数**恰好等于**上限时允许删除；<br>· 检查顺序：先前缀非空 → 预览分支 → 密码 → **命中超管（403）** → **上限（400）** → 真删。<br>  ⚠️ “命中超管”在“上限”之前：先报**真因**（碰到超管比“范围太大”具体，否则使用者会反复试前缀而搞不明白）；<br>  ⚠️ 两者都在**密码校验之后**：否则无密码者可拿本接口探测“这个前缀命中了多少人”。<br>· 依据：`docs/08` A236 |

| 24 | ★ **一键剧本（导演剧本库）** | `POST /api/director/script/save`、`GET /api/director/script/list?channel_id=X`、`POST /api/director/script/run`、`GET /api/director/script/status?channel_id=X`、`POST /api/director/script/abort`、`DELETE /api/director/script/{name}`（均需导演身份，且只对自己频道）。<br>· 动作**白名单固定四种**：`set_price` / `trigger_event` / `broadcast_news` / `force_liquidate`；<br>· 每步 `delay_s` = **本步执行前**的等待；上限：单步 600s、总时长 900s、步数 50；<br>· ★★ **`run` 是异步的**：它只返回“**已启动**”（`status="running"`），真实进度靠 `GET /script/status` 轮询。<br>  ⇒ 把 `run` 的成功当成“已跑完”是**静默失效**（剧本里有几十秒的 delay）；<br>· `/script/status` 返回 `{running, state}`；`state=null` 表示**从未跑过**。进度字段有两个：<br>  `done_steps`（已完成）与 `current_step`（正在执行的那一步）—— **画进度条必须用前者**（用后者会先到 100% 再卡一下）；<br>· `POST /script/abort` 是**协作式**的：执行器在每步之间检查标记（最迟 0.5 秒生效），<br>  **已执行过的步骤不会回滚**（剧本是逐步施加，不是事务）；<br>· `DELETE /script/{name}`：`channel_id` 在**请求体**里；名字不存在时返回 `deleted: false` 而**不是**错误（删除幂等）；<br>· ⚠️ 同一频道同时只允许一个剧本在跑（要换先中止），否则 400；<br>· 依据：`docs/08` A270 |
| 25 | ★ **`request.get` / `request.delete` 的参数位置（前端封装）** | 本项目的 `request` 封装：`get(url, **params**)`、`post(url, **data**)`、`delete(url, **params**, options)` ——<br>**`delete` 的第二参是查询参数，不是请求体**。<br>· 要带 DELETE 请求体必须写第三参 `{ data: {...} }`（如 `deleteDirectorScript` / `deleteUser`）；<br>· ⚠️ 写在第二参会**静默变成 `?channel_id=`** → 后端拿不到 body；<br>· 依据：`docs/08` A271 |
---

## 四、改接口时的检查清单

新增/改动接口后，逐项确认：

- [ ] **路由已注册** `app/api/router.py`（漏了会 404，且**没有报错**）
- [ ] `summary` + `description` 是**中文**（`/docs` 直接展示给使用者）
- [ ] 响应模型有完整 `Field(description=...)`
- [ ] 权限依赖选对：`CurrentUser` / `OptionalUser` / `DirectorUser` / `SuperDirectorUser`
- [ ] 写操作有 `await session.commit()`
- [ ] **新增了测试**（`tests/test_api_*.py`）
- [ ] 若路径可能与其他路由冲突，确认**注册顺序**
- [ ] 跑 `python -m pyflakes app/api/xxx.py` 与 `pytest -q`
- [ ] ★ 若改的是**字段级契约**（新增字段 / 可空语义变化），补进本文档**第三节的约定表**
  —— ⚠️ 别指望用「路径数 / schema 数没变」来发现自己漏了（2026-10-12 就发生过两次：
  成就的 `condition_text`、品种的 `current_average` —— 五个数字一个都没变）
- [ ] ★ 若**推翻/修改了旧裁定**，去 `docs/08` 把那一行标记为**已撤销**并写明理由
  —— ⚠️ 还要搜一遍**测试里的“反向断言”**：A33 曾被写成
  `forbidden = {"subject_averages", "implied_average"}`（“不许出现这些字段”），
  旧裁定一倒，那条测试就变成拦路的了（不去搜就只能等它变红才发现）

> ⚠️ **验证路由是否真的挂上**：用 `app.openapi()['paths']` 检查，
> **不要**靠 `app.routes` 递归 —— FastAPI ≥0.130 的 `_IncludedRouter` 是惰性包含，
> 递归展开会丢掉 `/api` 前缀，让人误以为「路由没挂上」（`docs/08` 记录过这个坑）。

- [ ] ★★ 若新增了 **WS 消息字段或改了广播受众**，确认**受众是按域的**
  —— 用 `manager.broadcast_all()` 发**行情/锁状态**这类“属于某个市场的数据”是错的：
  会把大厅的帧送进频道连接，而前端两个行情域共用一张 `prices` 表（`docs/09` S21）。
  验证方式：在服务端拿一条频道连接，看它到底收到了哪些 `channel_id` 的帧
  （`backend/scripts/verify_broadcast_scope.py` 就是这个探针）。

---

## 五、相关文档

| 文档 | 内容 |
|:--|:--|
| `/docs`（Swagger UI） | **真正的接口文档**，永远与代码同步 |
| `docs/04-WebSocket协议.md` | WebSocket 协议（OpenAPI 不含） |
| `docs/08-规则决策记录.md` | 规则层面的取舍（如为什么没有「验证密码」接口） |
| `frontend/src/api/*.ts` | 前端封装 —— 每个文件头都写了对应后端的契约要点 |
