FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY container/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 只拷问答需要的代码。backend/config.json 绝不进镜像，由 bootstrap 生成。
# app/ 由 build.sh 在构建前从 ../backend/app 复制进 cloudflare/container/app。
COPY container/app /app/backend/app
COPY container/fetch_snapshot.py /app/fetch_snapshot.py
COPY container/server.py /app/server.py

EXPOSE 8080

CMD ["sh", "-c", "python /app/fetch_snapshot.py && uvicorn server:app --host 0.0.0.0 --port 8080"]
