FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY telemetry ./telemetry

RUN install -d -o 10001 -g 10001 /data
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "telemetry.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
