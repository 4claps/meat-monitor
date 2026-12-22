FROM python:3.12-slim

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the application code.
COPY app/ ./app/

# SQLite history lives here; mount a volume to persist it across rebuilds.
RUN mkdir -p /data
VOLUME /data

ENV PYTHONUNBUFFERED=1 \
    DB_PATH=/data/grill.db

EXPOSE 8000

CMD ["python", "-m", "app.main"]