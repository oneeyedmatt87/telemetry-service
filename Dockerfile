FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY telemetry ./telemetry
COPY scripts/__init__.py scripts/seed_demo.py scripts/seed_telemetry.py scripts/telemetry_client.py ./scripts/

RUN install -d -o 10001 -g 10001 /data /data/store
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "telemetry.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
