# 04 · WebSocket 协议

> **本文档由代码自动生成 —— 请查看数据源，不要在这里手写内容。**
>
> 数据源：
> - **协议真源（权威）**：`backend/app/schemas/ws.py` —— 消息信封、全部消息类型、全部关闭码
> - **服务端实现**：`backend/app/ws/`（`game.py` / `channel.py` / `director.py` / `manager.py` / `deps.py`）
> - **前端契约**：`frontend/src/types/ws.ts`（TypeScript 类型，与后端逐字段对应）
> - **前端客户端**：`frontend/src/utils/websocket.ts`（重连策略 / 心跳 / 关闭码文案）

---

## ⚠️ 关于「自动生成」的诚实说明（请先读这段）

| | 现状 |
|:--|:--|
| **协议内容由代码定义** | ✅ 是。类型与关闭码都是 `schemas/ws.py` 里的常量/枚举 |
| **存在自动生成脚本** | ❌ **没有**。本文档是**占位**，指向数据源 |
| **OpenAPI 涵盖 WS 吗** | ❌ **不涵盖**。OpenAPI 规范不描述 WebSocket，因此 `/docs` 里**看不到**任何 WS 端点 |

> ⚠️ 最后一条是关键：**WS 协议是全项目唯一「自动文档帮不上忙」的部分**，
> 必须读代码与人写的说明。这也是本文件存在的意义 ——
> 直接把「该读哪几个文件、有哪些坑」列出来（`docs/09` S1 同类问题）。

---

## 一、⚠️ 一个真实的双真源（必须知道）

协议定义**同时存在于两处**：

| 位置 | 内容 |
|:--|:--|
| `backend/app/schemas/ws.py` | 消息类型枚举 `WsMessageType`、关闭码 `WS_CLOSE_*` |
| `frontend/src/types/ws.ts` | `WsMessageType` 联合类型、`WsPayloadMap`（每种消息的载荷形状） |

**没有任何机制保证两边同步** —— 这属于 `docs/09` S5 那一类
「两份真源，写错了不报错」的风险。当前能保证一致，靠的是：

1. **后端是唯一发送方**：前端只解析，不构造业务消息（除 `ping`）。因此以后端为准。
2. **前端有 `WsPayloadMap`**：新增消息类型时会在 switch/`if` 分支里暴露缺失（但不保证）。
3. `frontend/src/types/ws.ts` 的文件头写明了「与后端 `schemas/ws.py` 对应」。

**改协议时的纪律**：改 `schemas/ws.py` 之后，**必须**回头改 `types/ws.ts`，
并在 `websocket.ts` 的关闭码文案表里补上新码（否则玩家看到的是后端英文 reason）。

---

## 二、三个端点

| 端点 | 文件 | 用途 | 认证 |
|:--|:--|:--|:--|
| `/ws/game` | `ws/game.py:74` | Mode A 全局行情、事件、新闻、强平通知 | **可选**（带令牌→已登录；不带→匿名访客，**只收公共消息**） |
| `/ws/channel/{channel_id}` | `ws/channel.py:66` | 频道内行情、玩家状态、频道状态 | 令牌 + 频道成员（强制） |
| `/ws/director/{channel_id}` | `ws/director.py:79` | 导演控制台（价格/事件/玩家/日志推送） | 令牌 + 导演身份（强制） |

> ★ **只有 `/ws/game` 是可选鉴权**（匿名玩家要能玩 Mode A 这个开放沙盒）。
> 另外两个一律强制 —— 频道与导演数据都是私有/管理数据。
>
> ★ 可选鉴权**不等于**无鉴权：
> · **没带令牌** → 匿名访客（合法）；
> · **带了但无效/过期/账号不存在** → **仍然 4001**。
>   降级为匿名会让客户端以为仍登录着，界面正常却收不到持仓与强平通知，
>   而且永远不会触发重新登录 —— 属于 `docs/09` 那类静默失效。
>   前端 4001 是**终止性关闭码**，会引导用户重新登录。

> ⚠️ **路径是硬编码字面量**，**不受 `WS_PREFIX` 环境变量控制**。
> `WS_PREFIX` 只被传给一个拼启动日志的函数 —— 改它会让日志**说谎**
> （`docs/09-静默失效清单.md` 的 **S1**；该字段仍留在 `config.py`，但已从 `.env.example` 删除）。

**令牌怎么传**：`?token=<JWT>`（query 参数）。
浏览器 WebSocket API 不支持自定义请求头，这是标准做法。
⚠️ 因此**令牌会出现在服务器访问日志里** —— 生产环境需确保日志访问受限，
且令牌有效期不可过长（当前 access 7 天）。

---

## 三、消息信封

```json
{
  "type": "tick",
  "channel_id": 0,
  "timestamp": 1759930800123,
  "data": { "prices": { "MAT": 8.1, "CHN": 6.4 } }
}
```

| 字段 | 说明 |
|:--|:--|
| `type` | 消息类型（见第四节） |
| `channel_id` | 频道 ID；**`0` 表示 Mode A 全局频道** |
| `timestamp` | **epoch 毫秒**（决策 **W1**；曾写作 D1，已统一） |
| `data` | 载荷，形状随 `type` 变化 |

### ⚠️⚠️ 单位陷阱：`timestamp` 是**毫秒**，而 K 线的 `time` 是**秒**

| 位置 | 单位 |
|:--|:--|
| WS 信封 `timestamp` | **毫秒** |
| `ticks` 表 `ts` 列 | 毫秒 |
| K 线桶、限价单过期、事件调度 | 毫秒 |
| **K 线接口返回的 `time`** | **秒**（lightweight-charts 要求） |

**K 线的秒是全系统唯一的秒边界**（`docs/08` 记录）。
写错不会报错，只会把图画到 5 万年后 —— 因此在 schema、接口描述、
前端类型、测试（正则 + 位数 + 区间三重）四处都做了防护。

**构造消息请用 `build_message()`**（`schemas/ws.py`），不要手写 dict ——
三个字段少一个前端就要做兼容，而 `timestamp` 的类型（毫秒/秒）最容易写错。

---

## 四、消息类型

**共 17 个**：16 个服务端→客户端 + 1 个客户端→服务端。

### 服务端 → 客户端（16）

| type | 载荷要点 | 由谁发 |
|:--|:--|:--|
| `connected` | `user_id`（**匿名为 null**）/ `role`（匿名为 `guest`）/ **`is_anonymous`** / `channel_id` / `is_global` / `server_time_ms` / `heartbeat_interval_s` | 连接建立后立即 |
| `snapshot` | `prices`（首屏完整行情） | 连接后紧跟 `connected` |
| `tick` | `prices: {symbol: price}`、`event_tag` | tick 任务（每 500ms） |
| `event` | `event_type` / `symbols` / `magnitude` / `description` | 事件任务 |
| `news` | `content` / `symbol` / `source` / `ts` / **`kind`** / **`event_type`** / **`direction`** / **`sentiment`** | 事件任务、导演公告、**分红到账**（单发） |
| `player_update` | `user_id` / `balance` / `positions` | 余额或持仓变化时 |
| `liquidation` | **见下方单独说明** | 强平巡检、导演强平 |
| `announcement` | `content` | 导演广播 |
| `channel_status` | `status` / `can_trade` | 频道状态切换 |
| `trade_result` | `success` / `order_id` / `message` | 下单结果（REST 为主，WS 为辅） |
| `achievement` | `code` / `name` / `description` | 成就解锁 |
| `price_set` | `symbol` / `price` | 导演改价（Mode B/C） |
| `subscribed` | `channel_id` / `topics` | 订阅确认 |
| `pong` | `server_time_ms` | 回应客户端 `ping` |
| `error` | `code` / `message` | 非致命错误（**不关连接**） |

> **`news` 的 `kind`（信号分级，本输新增）**
> 前端据此决定呈现方式，**不靠猜事件名**：
>
> | kind | 含义 | 前端呈现 |
> |:--|:--|:--|
> | `signal` | 影响判断（事件 / 插针 / 公告 / 分红） | Toast 或全屏弹窗 |
> | `flavor` | 纯氛围（校园花边，不影响任何数值） | 底部滚动条 |
>
> ⚠️ **缺省与未知值一律按 `signal` 处理**（与 `models/news.py` 的
> `server_default`、`engine.news.news_kind` 同一取呉）：
> 把信号误当氛围会让玩家**不知情地持仓**；反向只是多看一个弹窗。
>
> ★ 具体弹 Toast 还是弹窗由 **`event_type`** 决定（小测/月考核 Token，
> 期末/适应性/黑天鹅/插针/公告弹窗）——映射在前端 `stores/signal.ts`
> 的 `SIGNAL_SPECS` 里，未配映射的类型会走默认 Toast 并在 DEV 下打警告。
>
> ⚠️ `magnitude`（幅度）**不在 news 里** —— 它只在 `event` 消息中，
> 这是刻意的（设计文档 5.3：新闻不得暴露具体数字）。
> 弹窗要显示涨跌幅时，从 `event` 消息取并与 `event_type` 校对，
> 取不到就**不显示**（宁可不显示，不编数字）。
>
> **`news` 既会广播、也会单发**（A116/A118）：
>
> | 来源 | 范围 | 用途 |
> |:--|:--|:--|
> | 事件 / 插针 / 公告 | 频道（或全局广播） | 所有人都该看到的市场消息 |
> | **分红到账**（`event_type='dividend'`） | **`send_to_user`（只发给本人）** | 个人金额，不能给别人看到 |
> | **分红分摊**（`event_type='dividend_deducted'`） | **`send_to_user`（只发给本人）** | 被扣钱的人也要知道钱去哪了 |
>
> ### ★ `event_type` 取值表
>
> | event_type | 含义 | 默认表现 | 金额字段 |
> |:--|:--|:--|:--|
> | `quiz` | 小测 | Toast 3s | — |
> | `monthly` | 月考 | Toast 4s + 轻震 | — |
> | `final` / `adaptive` | 期末 / 适应性 | 全屏弹窗 | — |
> | `black_swan` | 黑天鹅 | 全屏弹窗 + 红闪 + 震动 | — |
> | `pin` | 导演插针 | 全屏弹窗 | — |
> | `announcement` | 导演公告 | 全屏弹窗 | — |
> | `dividend` | 分红到账 | Toast 3s | `amount >= 0` |
> | `dividend_deducted` | 分红分摊（净额为负） | Toast 3s | `amount < 0` |
>
> ⚠️ **新增取值时必须同时改三处**：后端发送处、
> `frontend/src/stores/signal.ts` 的 `SIGNAL_SPECS`、本表。
> 漏掉 `SIGNAL_SPECS` 不会报错 —— 前端会落到「未知类型」默认规格（DEV 下只警告一次），
> 表现是“能用但用错了方式”（属于 `docs/09` 那类静默失效）。
>
> ### ★★ 分红类消息的 `amount` 契约（本节最容易做错）
>
> 分红类消息额外携带 `amount` / `received` / `deducted` / `scope`：
>
> ```
> amount = received − deducted     ← 等于该玩家本轮**余额的真实变化**
> ```
>
> · `amount > 0` → `event_type='dividend'`（标题「分红到账」）
> · `amount < 0` → `event_type='dividend_deducted'`（标题「分红分摊」）
>
> ★ 为什么要跟**净额**走而不得只看“收到多少”：
>   一个玩家可能**同时**持有班级（吃分红）与浮亏仓（被扣分摊），
>   而扣款额可以直接超过他的分红（他的余额是**减少**的）。
>   若这时还发「分红到账 +50」，玩家会看到**标题说到账、数字说 +50、
>   而余额少了 25** —— 同一个屏幕三个信号互相矛盾。
>
> 前端**不需要自己做减法**：直接拿 `amount` 显示，符号就是方向。
> 若要做明细页，`received` / `deducted` 也都在（不用去正则解析中文文案）。
> 每人**每轮最多一条**（既收又扣的人不会收到两条）。


### 客户端 → 服务端（1）

| type | 说明 |
|:--|:--|
| `ping` | 心跳（客户端每 25 秒发一次） |
| ⚠️ `trade` | 文档 15.3 里定义过，但**本系统不使用** —— 交易一律走 REST `POST /api/trade/order`（后端明确不收 WS 交易指令）。保留类型是为了不破坏文档示例 |

### ★ `liquidation` 的载荷（最复杂的一个，且分两条路径）

| 字段 | 说明 |
|:--|:--|
| `user_id` / `total_loss` / `reason` | 基础（文档定义）。⭐ `total_loss` 现在是**净盈亏（含手续费）** = 平仓盈亏 − 手续费 |
| `balance_after` / `closed_count` / `is_insolvent` | 强平后状态（`balance_after` 是**结算后**的值） |
| `pnl` / `fee` / `net_pnl` | 盈亏拆分（毛盈亏 / 手续费 / 净额），弹窗展示用 |
| `closed[]` | 每笔被平持仓：`symbol` / `side` / `quantity` / `close_price` / `open_price` / `pnl` |
| `action_code` / `action_label` | **去向**：`buji` / `stay` / `rooftop` |
| `action` | 嵌套对象形式（与上面两个字段并存，历史原因） |
| `by_director` | 是否由导演手动强平 |

> **⚠️ 这里曾经有两个缺口，值得记一笔**（`docs/08` **A47** / **A109**）：
> 1. **自动强平**（tick 巡检）以前只传 `user_id`，把 `result.action`（去向）
>    与 `result.closed`（**含强平价**）全丢了 —— 于是最常见的那条路径
>    前端拿不到去向，「上天台」画面**永远出不来**，强平价**永远显示「—」**。
> 2. **三条路径的字段不一致**：`balance_after` 与盈亏拆分只在巡检路径给，
>    **导演强平**（现场最常用的一条）没给 —— 弹窗的「强平后余额」就一直是空的；
>    而且 `total_loss` 当初传的是**毛盈亏**，不包含手续费。
>    现已三条路径（巡检 / 插针 / 导演强平）**统一口径**。
>
> ⭐ **净额一律以 `total_loss` 为准**：`pnl − fee` 自行相减可能因各自四舍五入差 0.01。

### DROPPABLE_TYPES：只有 `tick` 可以丢

队列满时**只丢 tick**（行情可再生，500ms 后就有新的）。
`liquidation` / `announcement` / `trade_result` 等**必须送达** ——
队列满说明客户端已彻底跟不上，此时**直接断开**（4008）比悄悄丢关键消息更安全。

---

## 五、关闭码（8 个）

定义在 `schemas/ws.py`，文案在 `frontend/src/utils/websocket.ts`。

| 码 | 常量 | 含义 | 前端是否自动重连 |
|:--|:--|:--|:--|
| `1000` | `WS_CLOSE_NORMAL` | 正常关闭 | — |
| `1013` | `WS_CLOSE_UNAVAILABLE` | 服务暂不可用（DB/Redis 熔断） | ✅ 重连 |
| `4001` | `WS_CLOSE_AUTH_FAILED` | 认证失败（无令牌/令牌无效） | ❌ **不重连** |
| `4003` | `WS_CLOSE_FORBIDDEN` | 无权限（非频道成员 / 非导演 / 被封禁） | ❌ **不重连** |
| `4004` | `WS_CLOSE_NOT_FOUND` | 频道不存在 | ❌ **不重连** |
| `4005` | `WS_CLOSE_KICKED` | 被导演踢出 | ❌ **不重连** |
| `4008` | `WS_CLOSE_SLOW_CONSUMER` | 消费过慢，队列满 | ✅ 重连 |
| `4009` | `WS_CLOSE_REPLACED` | 同一账号在别处连接（新连接顶掉旧的） | ❌ **不重连** |

**⚠️ 为什么必须按关闭码区别对待**（`websocket.ts` 文件头，本协议最重要的一条设计）：

| 若不区分 | 后果 |
|:--|:--|
| `4001` 无限重连 | 每几秒打一次后端登录校验，把「令牌过期」变成持续的无效流量 |
| `4005` 自动重连 | 重连 → 立刻被再踢 → 再重连 → **重连风暴**。`4005` 特意与 `4008/4009` 区分开，就是为了让前端能识别「这是权限事件，不是连接问题」 |
| `4009` 自动重连 | **两个标签页无限互踢**（各退一步再连，反复） |

**另外两个客户端侧码**（不是协议约定，仅出现在前端）：

| 码 | 含义 |
|:--|:--|
| `1006` | 浏览器在**异常断开**（无握手关闭帧）时给的码 —— 断网、弱网最常见。**必须重连** |
| `4000` | 前端**本地**心跳超时主动关闭用的码（不属于协议约定） |

---

## 六、连接管理规则（容易被忽略的三条）

| # | 规则 | 后果 |
|:-:|:--|:--|
| 1 | **同一用户 + 同一频道只保留一条连接**（新连接以 `4009` 顶掉旧连接） | 同一账号开两个标签页会互踢。前端因此规定「全局行情 WS 只能有一个持有者」（`stores/game.ts`），由它 `suspend()/resume()` 在 Mode A 与频道之间**让出**行情源 |
| 1b | **匿名连接用唯一的负数合成 ID**，因此多个游客**不会**互踢 | 若所有游客共用同一个键（如都是 0/None），第二个游客连上就会把第一个顶掉 —— 表现为「多人看同一行情，总有人莫名断线」（`docs/08` A84）。因此登录/登出导致的重新连接也**不会**触发 4009（匿名是负数、真实用户是正数） |
| 2 | **`/ws/game` 与 `/ws/channel/{id}` 可以同时连**（去重键包含 channel_id） | 但**前端不能同时消费两路 tick** —— `prices` 是全局单例，两路会互相覆盖：Mode A 的 8.10 与频道的 3.00 每 500ms 交替 → 价格乱跳、K 线变缝合怪 |
| 3 | **心跳 25 秒 + 数据静默看门狗 3~5 秒** | 连接在但没 tick → 显示「**行情中断**」。价格静止比转圈更危险（玩家会以为「行情就是这个价」） |

> ⚠️ 第 3 条的两个阈值都可配置（`websocket.ts` 的 `DEFAULT_HEARTBEAT_MS` /
> `DEFAULT_STALE_THRESHOLD_MS`）。tick 间隔是 500ms，
> 静默阈值 5 秒 = 10 帧没动静才算异常，避免网络抖动就报警。

---

## 七、怎么调试

### 方式 1：浏览器 DevTools（最常用）

1. F12 → **Network** → 筛选 **WS**
2. 点某个连接 → **Messages** 标签：能看到收发的每一帧（含 JSON）
3. **看关闭码**：连接断开时点该条记录，`Close Code` 字段就是上表的码

### 方式 2：命令行（wscat / websocat）

```bash
# 需要令牌：先登录拿 access_token
TOKEN=$(curl -s -X POST http://localhost:8000/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"你的账号","password":"你的密码"}' | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

npx wscat -c "ws://localhost:8000/ws/game?token=$TOKEN"
```

连接后应立刻收到 `connected` + `snapshot`，之后每 500ms 一个 `tick`。

### 方式 3：看后端的连接统计

```bash
curl -s http://localhost:8000/health | python -m json.tool | grep -A5 websocket
```

`/health` 的 `websocket` 字段来自 `manager.stats()`（连接数、频道分布）。

---

## 八、改协议时的检查清单

- [ ] 改 `backend/app/schemas/ws.py`（类型/关闭码/`build_message`）
- [ ] **同步**改 `frontend/src/types/ws.ts`（`WsMessageType` + `WsPayloadMap`）
- [ ] 若新增**关闭码**：在 `websocket.ts` 的文案表补一行，并决定**是否重连**
      （权限类一律不重连）
- [ ] 若新增消息类型：在 `stores/game.ts` 或 `stores/channel.ts` 的 `onMessage` 分支加处理
      （**不加不会有任何报错**，消息会被静默忽略 —— `docs/09` S5 同类）
- [ ] 用 `build_message()` 构造，不手写 dict
- [ ] **`timestamp` 用毫秒**（不要跟 K 线的秒混）
- [ ] 跑 `pytest tests/test_ws.py -q`（约 1300 行，覆盖连接/顶替/踢出/降级）
- [ ] 若涉及强平：确认 `closed[]` 与 `action_code` 都带上了（见第四节那个缺口）

---

## 九、相关文档

| 文档 | 内容 |
|:--|:--|
| `docs/08-规则决策记录.md` | A18（`frozen`/`banned` 拆分）、A47（强平载荷补全）、A62（频道行情让出）、A66（`/api/director/prices`）、A30（配置值非法时用 `Field` 拦截，启动即失败） |
| `docs/09-静默失效清单.md` | S1（配置改了但日志说谎）、S5（键名写错不报错） |
| `docs/03-API接口文档.md` | REST 接口（OpenAPI **不含** WS） |
| `frontend/README.md` | 前端的 WS 消费方式（`stores/game.ts` 的行情源让出机制） |
