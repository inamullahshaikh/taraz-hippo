FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
# Railway sets PORT. The schema comes from 1_schema.sql .. 3_security_and_seed.sql, never from this service.
# exec: SIGTERM reaches uvicorn, so the SQL port (app/sql.py) rolls back and closes. --ws-*: 65 MiB frames for SQL apps
# on a laptop (HIPPO_API.md section 12a), one queued per socket, no deflate (a tiny frame could inflate to 64 MiB).
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*' --ws-max-size 68157440 --ws-max-queue 1 --ws-per-message-deflate false"]
