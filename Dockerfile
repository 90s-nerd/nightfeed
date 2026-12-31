FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NIGHTFEED_DATABASE_PATH=/app/data/rss_site_bridge.db \
    NIGHTFEED_START_SCHEDULER=1

WORKDIR /app

RUN mkdir -p /app/data

COPY pyproject.toml setup.py requirements.lock README.md LICENSE.md ./
COPY rss_site_bridge ./rss_site_bridge
COPY wsgi.py ./

# Playwright's bundled Node.js needs libatomic, which the slim image does not include.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir --require-hashes -r requirements.lock \
    && pip install --no-cache-dir --no-deps . \
    && python -m playwright install --with-deps chromium

EXPOSE 5000

CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "12", "--access-logfile", "-", "--access-logformat", "%(h)s %(t)s %(m)s %(U)s %(s)s %(L)s", "--error-logfile", "-", "--capture-output", "--log-level", "info", "wsgi:app"]
