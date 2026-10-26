# opentrader's web UI on your own server, behind a TLS proxy. See "Run it on your own server"
# in docs/self-hosting.md, and deploy/docker-compose.yml for Caddy in front.
#
#   docker build -t opentrader .
#
# The UI refuses to start until a login is set up (`opentrader ui login setup`, run in the
# container) and OPENTRADER_PUBLIC_URL is an https:// address. Everything it keeps (journal,
# login, encrypted secrets, chats) is in the /data volume.
#
# The same image runs the hosted gateway for several customers (`opentrader-hosted serve`, see
# deploy/docker-compose.hosted.yml), with /data as its root and /keys for the customers' keys.

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages ./packages
# every connector, from the lock file; installed into the image, not linked to the source
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim
RUN useradd --system --uid 10001 --user-group --home-dir /data --no-create-home \
        --shell /usr/sbin/nologin opentrader \
    && mkdir -p /data /keys && chown opentrader:opentrader /data /keys && chmod 700 /data /keys
COPY --from=build /app/.venv /app/.venv
# OPENTRADER_SECRETS=file: no OS keychain in a container, so saved keys go to the encrypted
# /data/secrets.json, under the key OPENTRADER_SECRETS_KEY_FILE (or _KEY) names. Keep that key
# out of the /data volume.
ENV PATH=/app/.venv/bin:$PATH \
    OPENTRADER_HOME=/data \
    OPENTRADER_SECRETS=file \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
USER opentrader
WORKDIR /data
EXPOSE 8700
ENTRYPOINT ["opentrader"]
# --behind-proxy: plain HTTP inside the container network, TLS at the proxy. Only addresses in
# OPENTRADER_TRUSTED_PROXY may connect, and only names from OPENTRADER_PUBLIC_URL are answered.
CMD ["ui", "--host", "0.0.0.0", "--port", "8700", "--behind-proxy", "--no-browser"]
