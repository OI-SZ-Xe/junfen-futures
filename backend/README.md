# 均分期货模拟交易系统 · 后端

以校园各科均分为标的物的**模拟**期货交易系统后端。FastAPI + SQLAlchemy 2.0（异步）+ Redis + WebSocket。

> **免责声明**：本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。成绩请靠踏实努力获得。

---

## 一、快速开始（本地，零外部依赖）

本地开发**不需要安装 PostgreSQL 或 Redis**：

* 数据库 → SQLite（`sqlite+aiosqlite://`），内存库跑测试、文件库跑本地开发
* Redis → `fakeredis`（内存实现，测试里自动替换）
* 部署时一次性换成 Railway 的 PostgreSQL 与 Redis

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate            # Windows
# source .venv/bin/activate       # macOS / Linux

pip install -r requirements.txt
pip install -r requirements-dev.txt

# 起服务（无需 PG / Redis，依赖缺失会自动降级，/health 会如实报告）
uvicorn app.main:app --reload
```

打开 <http://127.0.0.1:8000/docs> 即可用 Swagger UI 试接口。

```bash
pytest                            # 全量测试（580+ 用例，跑在内存 SQLite + fakeredis 上）
pytest tests/test_migration.py    # 只跑迁移相关测试
```

### 本地开发方式一：SQLite 文件库 + 迁移

```bash
# PowerShell
$env:ALEMBIC_DATABASE_URL="sqlite+aiosqlite:///./dev.db"; alembic upgrade head

# Bash
ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic upgrade head
```

### 本地开发方式二：SQLite 内存库 + create_all

```python
from app.core.database import Base
from app.core.sqlite_compat import register_sqlite_type_hooks
# 注册 BigInteger→INTEGER、JSONB→JSON 两个类型降级钩子（仅 sqlite 方言生效）
register_sqlite_type_hooks()
```

两种方式产出的 schema **完全一致**，由 `tests/test_migration.py::TestSchemaParity` 逐项守护。

---

## 二、数据库迁移（Alembic）

### 2.1 两条路径，同一套模型

| 场景 | 建表方式 | 说明 |
| :--- | :--- | :--- |
| 本地开发 / 单元测试 | `Base.metadata.create_all()` | 快，适合反复重建 |
| 生产 / 本地联调 | `alembic upgrade head` | 可版本化、可回滚，**唯一的生产建表方式** |

生产**只用 Alembic**，不跑 `create_all`。

### 2.2 地址解析优先级（`alembic/env.py`）

不硬编码任何连接串，按以下顺序取：

1. 环境变量 `ALEMBIC_DATABASE_URL` ← **迁移专用**，本地想用 SQLite 只改它
2. `alembic.ini` 的 `sqlalchemy.url` ← 模板里默认留空
3. `settings.DATABASE_URL` ← 与业务代码同一个真源

因此：**部署到 Railway 时不需要额外配置**，本地开发也只需设一个变量。

```bash
# PostgreSQL（部署）
DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db alembic upgrade head

# SQLite（本地，无需装 PG）
ALEMBIC_DATABASE_URL=sqlite+aiosqlite:///./dev.db alembic upgrade head
```

### 2.3 常用命令

```bash
alembic current                              # 当前版本
alembic history --verbose                    # 版本历史
alembic upgrade head                         # 升到最新
alembic downgrade -1                         # 回滚一步
alembic downgrade base                       # 全部回滚

alembic check                                # ★ 检查「模型」与「库」是否有差异（CI 用）
alembic upgrade head --sql > schema.sql       # 离线模式：只打印 SQL，不连库

# 生成新迁移（推荐用本项目脚本，见 2.5）
python -m scripts.gen_migration "add loan overdue fields"
```

### 2.4 生成的迁移长什么样

`alembic/versions/` 下的首个迁移建 16 张表：

```
users  channels  channel_members  orders  trades  positions  settlements  loans
ticks  news  channel_events  achievements  user_achievements  audit_logs
rooftop_records  director_logs
```

* 主键：`BIGSERIAL`（SQLite 上是 `INTEGER` 自增）
* 金额/价格/数量：`NUMERIC(18, 4)`；`channel_events.magnitude` 是 `NUMERIC(8, 4)`（百分比幅度）
* JSONB：`achievements.trigger`、`audit_logs.detail`、`channel_events.symbols`、`channels.script`、`director_logs.detail`
* 外键：22 条（**仅指首个迁移的 16 张表**），**全部**显式声明 `ondelete`（`CASCADE` 或 `SET NULL`）
* 复合主键：`channel_members(channel_id, user_id)`、`user_achievements(user_id, achievement_id)`
* 枚举：16 个 `VARCHAR + CHECK`（不用 PG 原生 ENUM，避免日后增删值要 `ALTER TYPE`）
* 索引：34 个（同样仅指首个迁移）

> 另有 **2 张表由增量迁移**加入（上面的清单只指首个迁移）：
> `director_applications`（P24）与 `channel_accounts`（频道资金独立，见 `docs/08` 第四十节）。
> 全库现在共 **18 张**，以 `tests/test_migration.py` 的 `EXPECTED_TABLES` 为准。

### 2.5 生成迁移：用 `scripts/gen_migration.py`（不要直接 autogenerate）

```bash
cd backend
python -m scripts.gen_migration "add xxx"     # 用一个临时 SQLite 作基准，无需 PG
```

它做三件事：
1. 用临时 SQLite 库充当「空数据库」反射基准 → **本地无需 PostgreSQL 即可 autogenerate**；
2. 调 `alembic revision --autogenerate`（官方代码路径，产物仍按模型声明渲染 PG 类型）；
3. 自动修正 **三类已知渲染缺陷**，并把修正清单写进生成文件的头部注释（可审计）。

这三类缺陷都是实测踩到的，直接 autogenerate 会出问题：

| 编号 | 现象 | 后果 | 修法 |
| :--- | :--- | :--- | :--- |
| **N1** | `postgresql.JSONB(astext_type=Text())` —— `Text` 未导入 | 迁移一执行就 `NameError`，**完全跑不起来** | 补成 `sa.Text()` |
| **N2** | 枚举列渲染出**两条**相同 SQL 的 `CHECK` | 库里同一个 CHECK 出现两次（名字还不同），与模型漂移 | 列类型改 `create_constraint=False`，删掉重复行 |
| **N3** | `server_default` 按 SQLite 方言编译成 `(CURRENT_TIMESTAMP)` | 反过来，若用 PG 渲染成 `now()`，**SQLite 不支持 `DEFAULT now()`**（实测语法错误） | 改成 `sa.func.now()`：PG→`now()`，SQLite→`CURRENT_TIMESTAMP` |

> 生成后**仍需人工复核**，尤其是删列/改类型/重命名这类迁移 —— autogenerate 靠差异推断，这些场景容易判断错。

### 2.6 `alembic.ini` 为什么是纯 ASCII

Alembic 用 `encoding="locale"` 读该文件（见 `alembic/util/compat.py`）。
在中文 Windows 上 locale 是 GBK，写入中文会让**所有 alembic 命令**直接
`UnicodeDecodeError: 'gbk' codec can't decode byte ...`。
`PYTHONUTF8=1` **不能**解决（`"locale"` 取的是 `locale.getencoding()`，UTF-8 模式不改它）。
所以该文件保持纯 ASCII，中文说明放在 `alembic/env.py` 与本 README 里。

---

## 三、部署到 Railway

### 3.1 环境变量

在 Railway 的 Postgres / Redis 插件里复制连接串，按下表设置（变量名与 `app/core/config.py` 一致）：

| 变量 | 示例 | 说明 |
| :--- | :--- | :--- |
| `DATABASE_URL` | `postgresql+asyncpg://...` | Railway 给的是 `postgresql://`，**必须改成 `postgresql+asyncpg://`** |
| `REDIS_URL` | `redis://...` | 直接用插件给的值 |
| `JWT_SECRET` | 随机 48 字节 | `python -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `SUPER_DIRECTOR_PASSWORD` | 强密码 | 生产环境**必填**，否则启动直接失败 |
| `APP_ENV` | `production` | 生产环境会强制校验 JWT_SECRET 与超级导演密码 |
| `CORS_ORIGINS` | `https://your-app.vercel.app` | 逗号分隔，或 JSON 数组 |
| `ENABLE_SCHEDULER` | `true` | **多副本时只能有一个副本为 true**，否则行情会被重复推进 |
| `ENABLE_DB_TASKS` | `true` | 设为 false 可跳过撮合/巡检/计息/分红（只保留行情） |

> `ENABLE_DB_TASKS=false` 与自动熔断的区别：前者是**人为主动关闭**；
> 后者是「配了 DB 但连不上」时的**被动降级**（见 `app/core/db_guard.py`）。

### 3.2 部署步骤

```bash
# 1) 建库（把迁移升到最新版本）
railway run alembic upgrade head

# 2) 灌初始数据（42 条成就定义 + 超级导演账号；幂等，可重复执行）
railway run python -m scripts.seed_data

# 3) 起服务（Railway 会用 Dockerfile 的 CMD，或按下面手动起）
railway run uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

> 顺序很重要：**先 `alembic upgrade head`，再 `seed_data`**。
> 如果反过来，脚本会检测到「表不存在」并提示你先跑迁移（退出码 3），而不是抛一堆 SQL 报错。
>
> `seed_data` 需要 `SUPER_DIRECTOR_PASSWORD` 已配置；未配置时会**跳过超管创建**并返回退出码 1
> （出于安全考虑不会建空密码账号）。详见第四章「种子数据」。

### 3.3 部署自检

```bash
railway run alembic current        # 应显示首个迁移的版本号
railway run alembic check          # 应输出 "No new upgrade operations detected"
curl https://<your-app>/health     # 应返回 status=ok，dependencies 全为 ok
```

`/health` 会同时暴露两个熔断器的状态与 WebSocket 连接统计，排查降级问题很有用：

```json
{
  "status": "ok",
  "dependencies": {"database": "ok", "redis": "ok"},
  "db_tasks":    {"available": true, "skipped_total": 0, "next_retry_in_s": null},
  "redis_tasks": {"available": true, "skipped_total": 0},
  "market":      {"symbols_loaded": 11},
  "scheduler":   {"running": true, "job_count": 6},
  "websocket":   {"connections": 0, "online_users": 0}
}
```

---

## 四、种子数据（`scripts/seed_data.py`）

灌入系统运行所需的**配置数据**：42 条成就定义 + 超级导演账号。**幂等**，可重复执行。

```bash
cd backend

# 幂等灌入（已存在则更新）
python -m scripts.seed_data

# 开发环境重置：先清空种子数据再灌
python -m scripts.seed_data --reset

# 只看看会改什么，不写库
python -m scripts.seed_data --dry-run

# 生产环境也允许重置（危险，默认被拒）
python -m scripts.seed_data --reset --force
```

Railway 上：

```bash
railway run python -m scripts.seed_data
```

### 4.1 灌了什么

| 数据 | 数量 | 说明 |
| :--- | :--- | :--- |
| 成就定义 | **42** 条 | 八类：新手村 5 / 资金 6 / 连续 5 / 布吉天台 3 / 杠杆 5 / 贷款 5 / 隐藏 8 / 拍摄彩蛋 5 |
| 隐藏成就 | 5 条 | `hidden = TRUE`（仅拍摄彩蛋类，与设计文档 5.3.2 的 SQL 一致） |
| 超级导演 | 1 个 | 用户名/密码取自 `SUPER_DIRECTOR_USERNAME` / `SUPER_DIRECTOR_PASSWORD` |

**不灌品种数据**：8 科 + 3 班级的价格与 sigma 是价格引擎的**内存常量**
（`app/services/engine/symbols.py`），每 500ms 被引擎读写，落库毫无收益 ——
因此**没有 symbols 表**，也就不需要灌。

成就定义写在 `app/constants.py`（而不是脚本里），因为业务代码与种子脚本要共用同一份清单。

### 4.2 幂等是怎么做的

全部走 `INSERT ... ON CONFLICT (...) DO UPDATE`：

* `achievements` 按 `code` 冲突（唯一索引）→ 已存在则更新名称/描述/trigger/hidden
* `users` 按 `username` 冲突（唯一索引）→ 已存在则更新密码哈希与角色

所以**重复执行不会报错、不会产生重复行**。第二次执行的输出是：

```
成就定义（共 42 条，其中隐藏 5 条）：
  · 新增 0
  · 更新 0
  · 未变 42

超级导演账号 superdirector：
  · 无需改动
```

### 4.3 退出码

| 退出码 | 含义 | 处理 |
| :---: | :--- | :--- |
| 0 | 成功 | —— |
| 1 | 超管未创建（未配置 `SUPER_DIRECTOR_PASSWORD`） | 设置密码后重跑；成就会照常灌入 |
| 2 | 生产环境执行 `--reset` 未加 `--force` | 确认后加 `--force` |
| 3 | 数据库表不存在 | 先 `alembic upgrade head` |

### 4.4 `--reset` 会删什么

按「`user_achievements` → `achievements` → 超管账号」的顺序删除：

```
重置（已清理）：
  · user_achievements    删除 1 行
  · achievements         删除 42 行
  · super_director       删除 1 行
```

两个安全边界：

* **只删用户名匹配的超管**，不会误删普通玩家
* **生产环境默认拒绝 `--reset`**，必须显式加 `--force`

> `users` 的外键多为 `ON DELETE CASCADE`，删除超管会连带清掉其名下的从属数据
> （频道成员关系等）。开发重置场景可接受，生产环境请谨慎。

### 4.5 改了成就定义之后

1. 改 `app/constants.py` 里的 `ACHIEVEMENTS`，并递增 `SEED_VERSION`
2. `python -m scripts.seed_data`（会自动把变化的条目更新到库里）
3. `python -m scripts.seed_data --dry-run` 可先确认会改几条

`code` 是**唯一且不可变**的键——改名可以，改 `code` 会变成「新增一条 + 旧记录残留」。

---

## 五、贷款与成就

### 5.1 贷款规则（`services/loan.py`）

| 规则 | 值 | 说明 |
| :--- | :--- | :--- |
| 借款上限 | 200000 | `LOAN_MAX` |
| 同时笔数 | **最多 1 笔**未结清 | 必须还完才能再借，否则 409 `LOAN_ALREADY_ACTIVE` |
| 计息周期 | 每 30 秒一期（`LOAN_INTEREST_INTERVAL_S`） | —— |
| 利率 | 每期 5% **单利**（`LOAN_INTEREST_RATE`） | 不是复利：后续期数不再对本金产生的利息计息 |
| **计息基数** | **剩余未还本金 `remaining`** | ✅ 已确认。利息 = `remaining × 5% × 已过期数` |
| 大额门槛 | 借款 > 100000 必须 1 小时内还清 | `LOAN_DUE_THRESHOLD` / `LOAN_DUE_SECONDS`；**恰好 100000 不算大额** |
| 还款顺序 | **先本金，后利息** | 本金归零即结清，未付利息冻结（不再追讨） |
| 逾期 | 强制平仓**全部**持仓；仍资不抵债 → 上天台 | 逾期强平每笔只执行一次（幂等保护） |

**利息是「重算」而不是「累加」**：每次都用 `remaining × 5% × 期数` 直接覆盖 `loan.interest`。
好处是定时任务重跑、补跑、服务器重启后补算，结果**完全一致**（幂等），不会多收利息。
本金归零后 `calculate_interest` 直接返回冻结值，不再增长。

**计息口径只有一份**：`services/loan.compute_interest`。API 查状态、定时任务、还款时**都调它**，
因此「前端显示应付多少」与「还款实际扣多少」永远一致 —— 不会出现「显示 100 实扣 110」。

```bash
# REST 接口
POST /api/loan/borrow   { "amount": 120000 }   → 201（响应含 unlock 的成就）
POST /api/loan/repay    { "amount": 120000 }   → 200（含本金/利息拆分与冻结利息）
GET  /api/loan/status                          → 当前贷款 + 按此刻重算的利息 + 剩余期限
```

本地用 SQLite 就能全流程验证（见 `tests/test_loan.py`）：

```bash
pytest tests/test_loan.py -q          # 48 个用例：公式 / 借款 / 还款 / 逾期
```

### 5.2 成就系统（`services/achievement.py`）

42 条成就，八类：新手村 5 / 资金 6 / 连续 5 / 布吉天台 3 / 杠杆 5 / 贷款 5 / 隐藏 8 / 拍摄彩蛋 5。

**判定由业务事件驱动** —— 四个写路径在动作完成后调 `safe_check_achievements`：

| 写路径 | 事件 | 覆盖的成就 |
| :--- | :--- | :--- |
| `services/trade.place_order` | `leverage` | 小赌怡情(10×) / 大赌伤身(100×) / 梭哈(1000×) |
| `services/position.close_position` | `settlement` | 韭菜的自我修养 / 一夜暴富 / 十连跪 / 杠杆拉满… |
| `services/liquidation.finalize_liquidation` | `liquidation` + `rooftop` | 第一滴血 / 天台见 / 上天台（进阶） |
| `services/loan.borrow` / `repay` | `loan` / `repay` | 花呗少年（进阶）/ 1 小时极限 / 利息滚雪球 / 事到如今，最对不起的就是家人 |

三个设计要点：

1. **判定是纯函数**：`check_trigger(trigger, event, context)` 不碰数据库，
   因此 42 条成就的判定可以逐条单测（`tests/test_achievement.py` 对每条都给了
   「应命中」与「空数据不命中」两组断言）。
2. **绝不抛异常**：成就挂在交易热路径上，出任何问题都不能让「单下成了但报错回滚」。
   失败只在日志里留痕。
3. **未知 trigger.type 记 warning**：库里若出现代码不认识的触发条件，该成就永远解不开 ——
   这是静默故障，必须留痕（每类型每进程只警告一次，避免刷屏）。

成就定义在 `app/constants.py`（代码侧唯一来源），数据库 `achievements` 表是它的落库副本，
由 `python -m scripts.seed_data` 灌入。**新增成就后要重跑 seed**，否则该成就会因为库中无对应行而无法解锁
（日志里会提示）。

```bash
GET /api/achievement/list       # 定义 + 我的解锁状态（未解锁的隐藏成就不展示，只计数）
GET /api/achievement/unlocked   # 我已解锁的成就（按时间倒序）
```

---

## 六、频道与导演控制台（Mode B / C）

Mode A 是全局沙盒，**不需要频道**。频道是 Mode B / C 的载体：一个导演带若干玩家，
每个频道一条独立行情。

### 6.1 频道路由（`api/channel.py`）

| 方法 | 路径 | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| POST | `/api/channel/create` | 导演 | 创建频道（仅 B / C），状态 `waiting`，返回 **6 位邀请码** |
| POST | `/api/channel/join` | 玩家 | 凭邀请码加入，**大小写不敏感**，默认角色 `trader` |
| GET | `/api/channel/mine` | 登录 | 导演看自己创建的、玩家看自己加入的 |
| GET | `/api/channel/{id}` | 成员/导演 | 频道详情（玩家视角，**不含邀请码**） |
| GET | `/api/channel/{id}/players` | 成员/导演 | 玩家列表（余额/权益/浮盈/持仓数/在线） |
| POST | `/api/channel/{id}/leave` | 成员 | 离开并**平掉本频道全部持仓** |

邀请码要点：

* 6 位、字母数字混合，**排除易混淆字符**（`0 O 1 I L`）——这是要念给同学听、手抄在黑板上的码
* 库里统一存大写，匹配时把输入转大写；额外容忍空格与连字符（`AB-12CD` 也能进）
* 用 `secrets` 生成（邀请码是访问凭据，`random` 可被预测）

### 6.2 导演路由（`api/director.py`）

| 方法 | 路径 | 二次验证 | 说明 |
| :--- | :--- | :---: | :--- |
| POST | `/api/director/price` | — | 手动改价（Mode C 主要用） |
| POST | `/api/director/event` | — | 触发事件（quiz / monthly / final / adaptive / black_swan；也可自定义 symbols + magnitude） |
| POST | `/api/director/pin` | — | **插针**，幅度 ±100%，默认 `shift_path=True` |
| POST | `/api/director/liquidate` | ✅ | 强平指定账户 |
| POST | `/api/director/balance` | ✅ | 修改玩家资金（正加负减） |
| POST | `/api/director/announce` | — | 广播公告 |
| POST | `/api/director/start` `/pause` `/resume` `/end` | — | 频道状态切换 |
| POST | `/api/director/kick` | — | 踢出玩家（断开 WS + 删成员 + 默认平仓） |
| GET | `/api/director/logs` | — | 导演操作日志（排查「这一针是谁插的」） |

**敏感操作二次验证**：强平与改资金会直接改变玩家的钱，一次误点就能毁掉整场游戏。
因此这两个接口要求在 body 里再传一次登录密码：

```json
POST /api/director/liquidate
{ "channel_id": 1, "user_id": 5, "confirm_password": "你的登录密码" }
```

密码错误 → **403**（不是 401：用户已登录，只是这次操作授权不足）。
密码**绝不写进日志**（日志会被导出排查）。

### 6.3 频道行情与 Mode A 是两套独立价格

这是本项目最容易写错、也最难事后发现的地方：

| | Mode A（全局） | 频道（Mode B / C） |
| :--- | :--- | :--- |
| 存储 | `market._PRICE_MIRROR` | `market._CHANNEL_PRICE_MIRROR[channel_id]` |
| 推进者 | `tasks/tick_task.py`（500ms） | `tasks/channel_tick_task.py`（500ms） |
| 读取 | `get_current_price(symbol)` | `get_current_price(symbol, channel_id)` |

`get_current_price(symbol, channel_id)` 的解析规则：**频道有该品种价格就用频道价，
否则回退全局价**；不传 `channel_id` 时行为与以前完全一致（向后兼容）。

玩家在频道里的浮动盈亏、平仓价、玩家列表里的权益，**全部按频道价计算** ——
否则会出现「导演把 MAT 拉到 3.00，玩家的仓却说没亏」。

### 6.4 Mode B / C 的引擎注册表（`services/channel_engine.py`）

设计文档 13.1 里有 `get_channel_engine(channel_id)`，但项目里从来没有这个函数
（`ModeBEngine` / `ModeCEngine` 只被定义、从未被实例化）。本模块补上：

* 创建频道时按 `channel.mode` 建引擎（`B → ModeBEngine`，`C → ModeCEngine`）
* 频道状态缓存在内存（由 start/pause/resume/end 同步维护），tick 热路径**不查库**
* `tick_all_running()` 每 500ms 推进所有 `running` 频道并广播

> **Mode B 的价格会自己漂移**（导演拖的目标路径 + 随机扰动 + 均值回归），
> 这正是它的玩法；**Mode C 的 tick 不产生任何变化**（全靠导演手动改价）。

两个模式下 `set_price` 语义一致：Mode B 引擎本来没有 `set_price`（它是路径模型），
所以 Mode B 下实现为「插针到目标价 + 同步平移路径」—— 否则价格会立刻被均值回归拉走。

### 6.5 插针会解锁「插针受害者」

`POST /api/director/pin` 之后会**立即**对该频道玩家跑一次爆仓巡检：

```python
POST /api/director/pin
{ "channel_id": 1, "symbol": "MAT", "pct": -0.20 }   # 砸低 20%
→ { "ok": true, "detail": { "liquidated_user_ids": [5], ... } }
```

被这一针打死的玩家会解锁成就 `insert_victim`（「插针受害者」）。
这也是「插针导致爆仓」这个标记的**唯一来源**：
交给周期性 tick 巡检也能发现爆仓，但那时已经分不清是不是插针造成的。

### 6.6 本地验证

```bash
pytest tests/test_api_channel.py tests/test_api_director.py -q
# 40 + 79 个用例：创建/加入/离开/权限隔离/改价/事件/插针/强平/二次验证/状态流转/踢人
```

---

## 六之二、手动触发考试事件（`scripts/trigger_exam.py`）

> 用途：联调 / 拍摄现场「让前端弹一次窗」。走**完整链路**（引擎 → 行情 → 新闻 →
> 落库 → WS 广播），复用调度任务那份实现（`tasks/event_task.trigger_event_now`）。

```bash
# 默认：期末（在当前进程内执行）
python -m scripts.trigger_exam

# 指定类型 / 科目 / 幅度
python -m scripts.trigger_exam --event adaptive
python -m scripts.trigger_exam --event final --symbols MAT,PHY
python -m scripts.trigger_exam --event black_swan --magnitude 0.05

# ★★ 推荐：打到「正在运行的服务」上（这样前端才会真的弹窗）
python -m scripts.trigger_exam --via-api
python -m scripts.trigger_exam --via-api --url https://xxx.up.railway.app --event final

# 只校验参数、不触发
python -m scripts.trigger_exam --dry-run
```

### 必须先知道的三个事实

| 事实 | 说明 |
|:--|:--|
| **两种执行模式的差别** | 在 Shell 里跑脚本 = **新起一个进程**，而 WS 连接注册表与 Mode A 价格引擎都是**进程内存** —— 默认模式会真的写库，但**广播发给了 0 个客户端**（前端不弹窗）。`--via-api` 才是“真的推到浏览器” |
| **`--symbols` 是候选池，不是最终名单** | 事件影响几个仍由规则决定：小测 1~2 个、月考 2~4 个、期末/适应性取全池、黑天鹅 1~全池（设计文档 7.6） |
| **`--magnitude` 的符号会被忽略** | 方向在引擎里是「每个品种独立随机取正负」（设计文档 7.3）。报告里的 `directions` / 箭头才是实际方向 |

失败时**不会静默退出**：参数错 → exit 2（并列出可选值）；触发/落库/校验失败 → exit 1（并给出具体原因，如“数据库不可达”）。

---

## 七、目录结构

```
backend/
├── alembic/
│   ├── env.py                  # 迁移运行环境（URL 解析 / SQLite 模式 / 异步引擎）
│   ├── script.py.mako          # 迁移脚本模板
│   └── versions/               # 迁移文件（当前 6 个：initial + 5 个增量，含 channel_accounts）
├── alembic.ini                 # 纯 ASCII（原因见 2.6）；不写 URL
├── app/
│   ├── api/                    # REST 路由（auth / trade / position / leaderboard / loan / achievement）
│   ├── core/                   # 配置、数据库、Redis、安全、异常、日志、熔断、SQLite 兼容
│   ├── models/                 # SQLAlchemy 2.0 模型（18 张表）
│   ├── schemas/                # Pydantic 模型（含 WebSocket 消息协议）
│   ├── services/               # 业务服务（engine / market / trade / position / liquidation /
│   │                          #   loan / achievement / dividend / broadcast / channel_engine）
│   │                          # ★ wallet.py = 钱包抽象层（Mode A 与频道两套钱包的唯一读写入口）
│   ├── tasks/                  # 定时任务（tick / event / dividend / loan / health / presence）
│   ├── ws/                     # WebSocket（manager / deps / game / channel / director）
│   └── main.py                 # FastAPI 入口
├── scripts/
│   ├── gen_migration.py        # ★ 生成迁移并修正三类渲染缺陷（本地无需 PG）
│   ├── seed_data.py            # ★ 种子数据：42 条成就 + 超级导演（幂等 / --reset / --dry-run）
│   ├── reset_channel_data.py   # ★ 清空旧频道数据（频道资金独立上线时跑一次；--dry-run / --force）
│   ├── trigger_exam.py         # ★ 手动触发考试事件（完整链路；--via-api 才真广播到浏览器）
└── tests/                      # pytest（580+ 用例，内存 SQLite + fakeredis）
```

---

## 八、可选：Docker Compose（本地想用真 PG / Redis 时）

```bash
cd ..            # 回到项目根
docker compose up -d postgres redis
docker compose exec backend alembic upgrade head
```

平时开发**不需要**这步 —— SQLite + fakeredis 已能覆盖全部测试。

---

## 九、测试

```bash
pytest -q                                    # 全部
pytest tests/test_migration.py -q            # 迁移（schema 一致性 + 回滚）
pytest tests/test_tasks_degraded.py -q       # 依赖不可用时的降级行为
pytest tests/test_ws.py -q                   # WebSocket 协议与端点
pytest --junitxml=report.xml                 # 生成 JUnit 报告（CI 用）
```

| 测试文件 | 覆盖内容 |
| :--- | :--- |
| `test_engine.py` | 价格引擎（Mode A/B/C、事件概率、新闻模板） |
| `test_trade.py` | 交易三件套（下单/持仓/爆仓/杠杆分级/手续费） |
| `test_market.py` | 行情镜像与 K 线（fakeredis） |
| `test_dividend.py` | 分红分摊恒等式 |
| `test_api_auth.py` / `test_api_trade.py` | REST 接口契约、鉴权与越权防护 |
| `test_tasks_degraded.py` | DB/Redis 熔断、快速失败、日志降噪、API 503 |
| `test_ws.py` | WS 信封、连接管理、断线冻结、三个端点 |
| `test_migration.py` | 迁移源码静态校验 + 两条建表路径 schema 一致 + 回滚 |
| `test_seed_data.py` | 42 条成就定义、幂等灌库、`--reset`、dry-run、CLI 退出码 |
| `test_loan.py` | 计息公式（P2 口径）、借款校验、还款顺序与冻结、逾期强平 |
| `test_achievement.py` | 42 条 trigger 逐条判定、幂等解锁、未知类型告警、降级 |
| `test_api_channel.py` | 创建/加入/详情/玩家列表/离开 + 邀请码与权限校验 |
| `test_api_director.py` | 改价/事件/插针/强平/改资金/状态/踢人 + 二次验证 + 价格隔离 |

---

## 十、常见问题

**Q：本地没装 PostgreSQL，`uvicorn` 能起来吗？**
能。依赖缺失时开发环境**只记日志继续启动**（生产环境则直接启动失败）。`/health` 会返回
`status=degraded`，但行情引擎、WebSocket 推送、`/docs` 都正常 ——
因为价格写在内存镜像里，撮合/巡检/计息会被快速跳过（每个 DB 步骤 2 秒超时 + 30 秒熔断）。

**Q：`alembic` 报 `UnicodeDecodeError: 'gbk' codec ...`？**
`alembic.ini` 里混入了非 ASCII 字符。该文件必须是纯 ASCII（原因见 2.6）。

**Q：`alembic check` 报有差异？**
说明模型改了但没生成对应迁移。跑
`python -m scripts.gen_migration "描述"`，复核后提交。

**Q：为什么迁移文件里有 `sa.func.now()` 而不是 `now()`？**
为了让同一份迁移在 PostgreSQL 与 SQLite 上都能执行（见 2.5 的 N3）。

**Q：`ENABLE_SCHEDULER=false` 有什么用？**
① 单元测试（不让后台任务偷改数据库）；② 多副本部署（只让一个副本推行情，
其余设 false，避免价格被重复推进）。

**Q：为什么借款后马上还款，利息是 0？**
因为计息周期是 30 秒：未满一期不计息（`floor(已过秒数 ÷ 30)`）。这与「每 30 秒 5% 单利」的定义一致，
也让「借了立刻还」不额外收费。

**Q：`GET /api/loan/status` 的利息和我上次看到的不一样？**
它按**查询时刻**重算（定时任务每 30 秒才写库一次）。这样做是为了让玩家看到的数字与实际扣款一致
—— 三处（查询/任务/还款）共用同一个 `compute_interest`。

**Q：我改了频道价格，为什么 Mode A 的行情没变？**
这是设计如此，不是 bug。Mode A 与频道（Mode B/C）是**两套独立行情**：
`market._PRICE_MIRROR`（全局）与 `market._CHANNEL_PRICE_MIRROR[channel_id]`。
若导演改价能影响全局，Mode A 的随机游走会与导演的手动改价互相覆盖
（导演改完 500ms 就被 tick 任务改回去）。

**Q：导演踢了人，但那个人还能收到消息？**
检查是否走了 `manager.kick_user()`。它内部走 `_shutdown`（停 writer 任务 + 关 socket）。
若只从连接表里删掉结构，客户端 socket 会一直挂着直到超时 —— 表现就是「踢了但还在收」。
踢人的关闭码是 **4005**，前端应据此提示「已被移出频道」且**不自动重连**
（归入 4008/4009 会自动重连，然后被反复踢）。

**Q：为什么 `POST /api/director/liquidate` 要我再输一次密码？**
因为强平会直接改变玩家的钱。`/liquidate` 与 `/balance` 是仅有的两个敏感接口，
都需要 `confirm_password`。密码错误返回 403，且**状态完全不变**
（有用例专门验证「验证失败时持仓与余额原封不动」）。
