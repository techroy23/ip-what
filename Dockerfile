FROM python:3.12-slim

# ── System deps ─────────────────────────────────────────────────────────
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# ── Python ──────────────────────────────────────────────────────────────
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ── App code ────────────────────────────────────────────────────────────
COPY app.py .
COPY utils/ utils/

# ── Volumes ──────────────────────────────────────────────────────────────
# MMDB files are cached here (persistent across restarts)
VOLUME /data/db

# ── Non-root user (defense-in-depth) ──────────────────────────────────
RUN adduser --disabled-password --gecos '' appuser \
    && mkdir -p /data/db \
    && chown -R appuser:appuser /data/db
USER appuser

EXPOSE 3000

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "3000", "--no-access-log"]
