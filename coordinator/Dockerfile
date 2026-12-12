# Coordinator & App Broker (cloud). Build context: repository root.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY coordinator/broker_server_v2.py coordinator/port_map.json coordinator/dashboard.html /app/coordinator/
COPY coordinator/sdk/ /app/coordinator/sdk/
ENV BROKER_MODE=cloud BROKER_DATA_DIR=/data SERVICE_HOST={slug}
VOLUME /data
EXPOSE 8700
HEALTHCHECK --interval=15s --timeout=3s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8700/health', timeout=2).status == 200 else 1)"
CMD ["python", "coordinator/broker_server_v2.py", "--no-browser", "--host", "0.0.0.0", "--port", "8700"]
