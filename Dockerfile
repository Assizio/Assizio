# Assizio Core. Build with compose.yaml or install.sh as described in docs/DEPLOY.md.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS pango-build
# Debian trixie's packages lack two upstream security fixes. See THIRD-PARTY-NOTICES.md.
WORKDIR /src
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       build-essential meson pkgconf xz-utils patch libglib2.0-dev libharfbuzz-dev \
       libfontconfig-dev libfribidi-dev libfreetype-dev libthai-dev
ADD --checksum=sha256:2606252bc25cd8d24e1b7f7e92c3a272b37acd6734347b73b47a482834ba2491 \
    https://download.gnome.org/sources/pango/1.56/pango-1.56.3.tar.xz /src/
COPY build-support/pango/CVE-2026-147322.patch build-support/pango/CVE-2026-147323.patch /src/fixes/
RUN tar -xJf pango-1.56.3.tar.xz --strip-components=1 \
    && patch -p1 --batch --fuzz=0 < fixes/CVE-2026-147322.patch \
    && patch -p1 --batch --fuzz=0 < fixes/CVE-2026-147323.patch \
    && echo '2fefef8ce00b14d10e3421fad3cd4a37e591b550720f39c48baadca9e5012d8d  pango/break.c' | sha256sum -c - \
    && echo '4dd17b06057a1ed962324d88e584904b35b0410760a6514c5dd879378d2983d9  pango/pango-item.c' | sha256sum -c - \
    && CFLAGS="$(dpkg-buildflags --get CFLAGS) $(dpkg-buildflags --get CPPFLAGS)" \
       LDFLAGS="$(dpkg-buildflags --get LDFLAGS) -Wl,-z,now" \
       meson setup _build --prefix=/usr/local --libdir=lib --buildtype=release --wrap-mode=nofallback \
       -Dintrospection=disabled -Dbuild-testsuite=false -Dbuild-examples=false -Dxft=disabled \
       -Dfontconfig=enabled -Dfreetype=enabled -Dcairo=disabled -Dlibthai=enabled \
    && meson compile -C _build -j 2 \
    && DESTDIR=/dest meson install -C _build \
    && mkdir -p /out/lib /out/share/doc/pango \
    && cp -a /dest/usr/local/lib/libpango*.so* /out/lib/ \
    && cp COPYING pango-1.56.3.tar.xz fixes/*.patch /out/share/doc/pango/ \
    && chmod 644 /out/share/doc/pango/*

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

# WeasyPrint uses the patched libraries and the FreeType backend for PDF reports.
# The scheduler needs the IANA time zone database in both the application and worker.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       tzdata fontconfig libfontconfig1 libfreetype6 libglib2.0-0t64 libfribidi0 libthai0 \
       libharfbuzz0b libharfbuzz-subset0 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY --from=pango-build /out/ /usr/local/
RUN ldconfig && test -z "$(find /usr/lib -name 'libpango*.so*' -print -quit)"

WORKDIR /app
# requirements.lock is made from requirements.txt by dev/relock.sh: every package with the SHA-256 of its files, so pip
# refuses anything else (#501). Edit requirements.txt, then run the script; never edit the lock by hand.
COPY requirements.lock .
# Optional build-time trust bundle for organisations using a TLS proxy. It never enters a layer.
RUN --mount=type=secret,id=pip-ca,target=/etc/ssl/certs/ca-certificates.crt \
    pip install --no-cache-dir --require-hashes --no-deps -r requirements.lock
COPY app ./app
# The code stays read-only for the app's user whatever modes the build context had.
RUN chmod -R go+rX,go-w /app

USER assetreg
RUN python -c "from weasyprint import HTML; from weasyprint.text.ffi import pango; \
    assert pango.pango_version() == 15603; \
    assert HTML(string='<p>Assizio</p>').write_pdf().startswith(b'%PDF-')"
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=60s --timeout=5s --retries=3 --start-period=30s \
    CMD python -c "import sys, urllib.request; opener = urllib.request.build_opener(urllib.request.ProxyHandler({})); sys.exit(0 if opener.open('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"

# Web workers (#412): WEB_WORKERS sets how many Uvicorn processes serve requests (default 1, the safest: nothing in
# this image needs more, and each worker holds its own database pool and request threads, see docs/DEPLOY.md, "Web
# workers"). The sign-in limiters and the other shared state live in PostgreSQL, so any number behaves the same.
# /data holds uploaded branding files only; the database is PostgreSQL.
# Set FORWARDED_ALLOW_IPS to the reverse proxy's address so client IPs and https are trusted.
# Shell form on purpose: ${WEB_WORKERS} is read when the container starts; exec keeps uvicorn as the main process.
CMD ["sh", "-c", "exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --workers ${WEB_WORKERS:-1} --proxy-headers"]
