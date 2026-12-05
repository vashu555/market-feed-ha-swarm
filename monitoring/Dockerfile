# HA Lab Monitor (cloud edition). One image, two containers:
#   hamon-app          python /app/server.py      dashboard, alerts, push (no Docker socket)
#   hamon-dockerproxy  python /app/dockerproxy.py read-only gate to the Docker API (holds the socket)
FROM python:3.12-slim
RUN pip install --no-cache-dir cryptography==50.0.2
WORKDIR /app
COPY server.py dockerproxy.py monitor.py monitor.html monitor-sw.js ./
RUN mkdir /state && chown 65534:65534 /state
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=IST-5:30 MONITOR_STATE_DIR=/state
USER 65534
EXPOSE 8080
CMD ["python", "/app/server.py"]
