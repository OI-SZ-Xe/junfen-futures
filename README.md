# 均分期货模拟交易系统

> 以校园各科平均分为标的物的**模拟**期货交易平台，灵感来自《FX 战士久留美》。
> 灵感用于理解"杠杆放大心理"，**不鼓励任何形式的赌博**。

> ⚠️ **免责声明**：本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。成绩请靠踏实努力获得。

---

## 1. 项目简介

把初三学生熟悉的考试成绩——语文 / 数学 / 英语 / 政治 / 历史 / 物理 / 化学 / 体育——抽象成可买卖的"期货合约"，
把班级平均总分（素养班 / 平行班 / 差班）抽象成可吃分红的"现货"。
玩家用虚拟币作为资金，通过做多、做空、加杠杆赚取差价，或者持有班级现货吃分红。

**三种模式**

| 模式 | 名称 | 说明 |
| :--- | :--- | :--- |
| Mode A | 纯随机模拟器 | 开放式沙盒，价格随机游走 + 随机事件，无目标无通关 |
| Mode B | 半自动广播 | 导演设定目标路径 + 随机扰动，广播给授权玩家 |
| Mode C | 全手动广播 | 导演手动改价 / 触发事件，广播给授权玩家 |

---

## 2. 技术栈

| 层 | 技术 |
| :--- | :--- |
| 前端 | Vue 3.4+ / Vite 5 / TypeScript 5.3 / Pinia / Vue Router / Element Plus / Tailwind CSS / ECharts / TradingView Lightweight Charts / Axios |
| 后端 | Python 3.11+ / FastAPI / Uvicorn / SQLAlchemy 2.0 / Alembic / Pydantic v2 / python-jose / passlib+bcrypt / redis-py / websockets / APScheduler |
| 数据库 | PostgreSQL 16 + Redis 7 |
| 部署 | 前端 Vercel，后端 Railway，本地 Docker Compose |

---

## 3. 目录结构

完整目录树与逐文件说明见 [`docs/`](./docs) 或仓库根目录的《项目目录结构.md》。
整体骨架：

```
project/
├── frontend/            # Vue3 + Vite + TS 单页应用（玩家端 + 导演控制台 + 管理端）
├── backend/             # FastAPI 应用（API / WebSocket / 价格引擎 / 定时任务）
├── docs/                # 需求、设计、接口、部署文档
├── scripts/             # 脚手架生成、初始化数据、导出脚本
├── .github/workflows/   # CI/CD
├── docker-compose.yml   # 本地一键起 PG + Redis + 后端 + 前端
├── .env.example         # 环境变量模板
└── README.md
```

---

## 4. 快速开始

### 4.1 方式一：Docker Compose（推荐）

```bash
# 1. 准备环境变量
cp .env.example .env
# 修改 .env 中的 SECRET_KEY / POSTGRES_PASSWORD 等

# 2. 一键启动 PG + Redis + 后端 + 前端
docker compose up -d

# 3. 查看日志
docker compose logs -f backend

# 4. 访问
#    前端       http://localhost:5173
#    后端文档    http://localhost:8000/docs
#    数据库管理  docker compose --profile tools up -d adminer  → http://localhost:8080
```

### 4.2 方式二：本地手动启动

```bash
# --- 后端 ---
cd backend
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # 修改数据库 / Redis 连接
alembic upgrade head             # 建表
python -m scripts.seed_data      # 灌入品种、成就等初始数据
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# --- 前端 ---
cd frontend
npm install
cp .env.example .env.development
npm run dev
```

### 4.3 仅需数据库

```bash
docker compose up -d postgres redis
```

---

## 5. 核心规则速查

| 项目 | 规则 |
| :--- | :--- |
| 初始资金 | 100000 虚拟币 |
| 杠杆 | 0–1000 倍，按纯资金分级 |
| 手续费 | 0.01%，按成交金额，开平各收一次 |
| 滑点 | 无 |
| 交易单位 | 1 手 = 1 币，>1 手允许小数，最小 1 手 |
| 订单类型 | 市价单 + 限价单（限价有效期 3 分钟） |
| 爆仓 | 保证金率 ≤ 0.5% 触发，先平亏损最大 |
| 贷款 | 最高 200000，30 秒 5% 单利，先还本金，本金还完利息冻结 |
| 大额借款 | > 100000 必须 1 小时内还款，否则强制平仓 |
| tick 间隔 | 500ms，各科 σ_tick = 0.05% |
| 品种 | 语文/数学/英语/政治/历史/物理/化学/体育 + 素养班/平行班/差班 |
| 各科价格 | 均分 ÷ 10 |
| 分红 | 素养班 5%/5min，平行班 2.5%/5min，差班 1%/5min，体育 1%/10min |
| 爆仓后 | 按资产与欠款，按钮文案三选一：离开鹏城实验前往布吉中学 / 留在深圳实验 / 上天台 |

---

## 6. 开发约定

1. 后端模型统一使用 **SQLAlchemy 2.0** 风格（`Mapped[...]` + `mapped_column`）。
2. 前端组件统一使用 `<script setup lang="ts">`。
3. 所有配置走环境变量，**禁止硬编码密钥**。
4. REST 走 `/api/*`，WebSocket 走 `/ws/*`。
5. 提交前跑 `ruff check .`、`npm run lint`、`pytest`。

---

## 7. 许可与合规

- 许可证：[MIT + NO CLAUDE License (MITNC-1.0)](./LICENSE)（SPDX：`LicenseRef-MITNC-1.0`）。基于 MIT 条款，但明确排除 Anthropic, PBC 及其关联方、Claude 等使用；属于 source-available，并非 OSI 认证的开源许可证。
- 本项目**仅供学习、娱乐与拍摄**，不接入任何真实支付或交易接口。
- 匿名玩家本地存档加密，注册用户走后端鉴权。
- 片头片尾必须展示免责声明：**本片为虚构创作，所有交易均为模拟，不鼓励任何形式的赌博。成绩请靠踏实努力获得。**
