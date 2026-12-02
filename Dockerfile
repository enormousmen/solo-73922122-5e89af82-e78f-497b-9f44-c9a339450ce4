FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

ENV DB_PATH=/data/backuppolicy.db \
    PORT=8080

EXPOSE 8080
VOLUME ["/data"]

# 单 worker 多线程:SQLite 单写者,Store 内部已加锁
CMD ["gunicorn", "--chdir", "app", "-b", "0.0.0.0:8080", "--workers", "1", "--threads", "8", "app:app"]
