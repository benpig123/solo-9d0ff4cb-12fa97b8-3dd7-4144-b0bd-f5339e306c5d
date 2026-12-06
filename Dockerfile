FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先安装依赖，充分利用 Docker 层缓存
COPY requirements.txt .
RUN python -m pip install --upgrade pip \
    && pip install -r requirements.txt

# 拷贝服务代码与脚本
COPY app ./app
COPY scripts ./scripts

# 构建期生成随镜像提供的确定性演示样盘（compose 也可用 ./data 绑定挂载覆盖）；
# 同时预建异地来件收件目录（运行时 compose 把 ./data 绑到 /app/data，目录会在宿主机侧）
RUN mkdir -p /app/data/inbox /app/data/copies \
    && python scripts/make_sample_master.py --path /app/data/sample-master.raw

EXPOSE 8000

ENV MASTER_RAW_PATH=/app/data/sample-master.raw \
    INBOX_DIR=/app/data/inbox \
    COPY_STORE_DIR=/app/data/copies \
    HOST=0.0.0.0 \
    PORT=8000

HEALTHCHECK --interval=10s --timeout=8s --start-period=20s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5); sys.exit(0 if r.status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
