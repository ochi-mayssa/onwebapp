FROM python:3.12-bookworm

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DEBIAN_FRONTEND=noninteractive

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libcairo2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-2.0-0 \
    libglib2.0-0 \
    libxml2 \
    libxslt1.1 \
    && rm -rf /var/lib/apt/lists/*

# Fixed UID/GID keeps runtime file ownership deterministic and matches
# Dockerfile.browser plus the artifact volume bootstrap (10001:10001).
RUN groupadd --gid 10001 appuser \
    && useradd --create-home --uid 10001 --gid 10001 appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser . .

# Build static files and prepare runtime-writable paths before dropping root.
# The artifact directory is created with the runtime owner so a freshly created
# named volume inherits 10001:10001 even before artifact-init runs.
RUN mkdir -p /app/staticfiles /app/media /app/private_media /var/lib/onwebapp/automation-artifacts \
    && chown -R appuser:appuser /app/staticfiles /app/media /app/private_media /var/lib/onwebapp \
    && chmod 0750 /var/lib/onwebapp/automation-artifacts

USER appuser

RUN python manage.py collectstatic --noinput

EXPOSE 8000

# Migrations and one-time initialization are a dedicated deployment step, not
# part of the web container start command. See the `migrate` service in
# docker-compose.automation.prod.yml and docs/AUTOMATION_PRODUCTION_DEPLOYMENT.md.
CMD ["gunicorn", "websity_project.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "--timeout", "120"]
