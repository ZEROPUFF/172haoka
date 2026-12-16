FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 依赖只有 fastapi / uvicorn / pydantic，镜像很轻
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /app/backend/requirements.txt

# 后端代码（cloud_app.py 通过 `from app import ...` 引用 /app/backend/app）
COPY cloud_app.py /app/backend/cloud_app.py
COPY backend/ /app/backend/
# 顾客端静态页：cloud_app.py 写死的路径是 /app/frontend/dist
COPY index.html echarts.min.js china.json wechat-qr.jpg /app/frontend/dist/

# 运行时挂载：/app/backend/config.json（密钥）、/app/data（haoka.db）
RUN mkdir -p /app/data
VOLUME ["/app/data"]
EXPOSE 8123

WORKDIR /app/backend
HEALTHCHECK --interval=30s --timeout=3s --start-period=8s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8123/api/health', timeout=2)" || exit 1

CMD ["uvicorn", "cloud_app:app", "--host", "0.0.0.0", "--port", "8123"]
