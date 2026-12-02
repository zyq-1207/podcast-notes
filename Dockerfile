# 播客笔记 · 单容器部署
#
#   docker build -t podcast-notes .
#   docker run -p 8765:8765 \
#     -e PODNOTE_SHARED_LLM_KEY=sk-xxxx \
#     -e PODNOTE_SHARED_LLM_BASE=https://api.deepseek.com/v1 \
#     -e PODNOTE_SHARED_LLM_MODEL=deepseek-chat \
#     podcast-notes
#
# 不填共享 Key 也能跑，访问者需要自己在设置里填；转写默认用本地 Whisper。

FROM python:3.11-slim

WORKDIR /app

# 本地转写需要，不想要可以注释掉（镜像会小很多）
RUN pip install --no-cache-dir "faster-whisper>=1.0"

COPY . .

ENV PODNOTE_HOST=0.0.0.0 \
    PODNOTE_NO_OPEN=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8765

VOLUME ["/app/data"]

CMD ["python", "server.py"]
