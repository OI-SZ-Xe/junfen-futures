FROM python:3.12-slim

WORKDIR /app

# 系统依赖（asyncpg 编译需要）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# 先装依赖（利用 Docker 缓存层）
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# 再拷代码
COPY . .

# Railway 会注入 $PORT，本地默认 8000
CMD uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}