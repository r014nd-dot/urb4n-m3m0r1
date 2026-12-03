
# syntax=docker/dockerfile:1


FROM python:3.13-slim AS base


ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1


RUN apt-get update \
 && apt-get install -y --no-install-recommends tini procps \
 && rm -rf /var/lib/apt/lists/*


RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin app


WORKDIR /app


COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


COPY --chown=app:app boto.py .


USER app


# Polling only: the bot opens no port, so nothing is EXPOSEd.


# Fails only if the process is gone. Works in polling mode, where nothing listens.
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
  CMD pgrep -u app -f boto.py >/dev/null || exit 1


ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "boto.py"]

