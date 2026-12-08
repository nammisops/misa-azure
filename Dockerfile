# The API image. Python matches the local venv (3.12); slim keeps it small.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

# Dependencies first, code second. Docker caches each step, so editing the
# code doesn't reinstall every package on the next build.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

# Don't run as root: if the app is ever exploited, the attacker gets an
# unprivileged user, not root inside the container.
RUN useradd --system --uid 10001 api
USER api

EXPOSE 8000

# --proxy-headers: in Azure, requests arrive through Container Apps' ingress
# proxy; this makes the logs show the caller's IP instead of the proxy's.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
