FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RESERVATION_DB=/data/reservation.db \
    INVENTORY_FILE=/data/inventory.json

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# 数据目录存放 SQLite 库与（可选的）静态清单
RUN mkdir -p /data && adduser --disabled-password --gecos "" appuser \
    && chown -R appuser:appuser /data /app
USER appuser

EXPOSE 8000

# 单 worker：SQLite 单写者模型，配合 BEGIN IMMEDIATE 串行化写事务；
# 多 worker 会带来不必要的锁竞争，读接口仍由异步事件循环并发处理。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
