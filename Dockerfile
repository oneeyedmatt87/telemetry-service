FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt requirements-mvp2.txt ./
RUN pip install --no-cache-dir -r requirements-mvp2.txt
COPY telemetry ./telemetry

RUN install -d -m 0700 -o 10001 -g 10001 /auth
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "telemetry.mvp2.api:app", "--host", "0.0.0.0", "--port", "8000"]
