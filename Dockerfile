# Assizio image. The image name stays asset-register (deploy scripts use it): compose.yaml builds it as
# asset-register:<version>; ./install.sh does that for you (docs/DEPLOY.md). Not built in the development sandbox (no Docker daemon
# there): docs/FIRST-INSTALL-CHECKLIST.md is the first real build.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    XDG_CACHE_HOME=/tmp/.cache \
    SESSION_HTTPS_ONLY=true
# DATABASE_URL (PostgreSQL) has no default: compose.yaml builds it, or pass your own (docs/DEPLOY.md).

# uid 10001 as in earlier images, so an existing /data volume stays readable.
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin assetreg \
    && mkdir -p /data/branding \
    && chown assetreg:assetreg /data /data/branding && chmod 700 /data /data/branding

# WeasyPrint's libraries for PDF reports (2.48.0): Pango, its FreeType backend and HarfBuzz subsetting, the Debian
# packages WeasyPrint's documentation names for installing its wheel, and one font for text no other font covers.
# The scheduler needs the IANA time zone database in both the application and worker.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# requirements.lock is made from requirements.txt by dev/relock.sh: every package with the SHA-256 of its files, so pip
# refuses anything else (#501). Edit requirements.txt, then run the script; never edit the lock by hand.
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.lock
COPY app ./app
# The code stays read-only for the app's user whatever modes the build context had.
RUN chmod -R go-w /app

USER assetreg
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=60s --timeout=5s --retries=3 --start-period=30s \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"

# Web workers (#412): WEB_WORKERS sets how many Uvicorn processes serve requests (default 1, the safest: nothing in
# this image needs more, and each worker holds its own database pool and request threads, see docs/DEPLOY.md, "Web
# workers"). The sign-in limiters and the other shared state live in PostgreSQL, so any number behaves the same.
# /data holds uploaded branding files only; the database is PostgreSQL.
# Set FORWARDED_ALLOW_IPS to the reverse proxy's address so client IPs and https are trusted.
# Shell form on purpose: ${WEB_WORKERS} is read when the container starts; exec keeps uvicorn as the main process.
CMD ["sh", "-c", "exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --workers ${WEB_WORKERS:-1} --proxy-headers"]
