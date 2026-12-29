FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir /data && chown 10001:10001 /data
COPY app.py .
USER 10001
ENV DB_PATH=/data/queue.db
CMD ["uvicorn","app:api","--host","0.0.0.0","--port","8080"]
