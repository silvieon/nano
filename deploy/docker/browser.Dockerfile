# The browser daemon: Python + Playwright + Chromium (kept out of nano/daemons,
# which stays small). Build from the repository root:
#   docker build -f deploy/docker/browser.Dockerfile -t nano/browser:0.2.0 .
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
WORKDIR /app
COPY proto/python proto/python
COPY daemons/sdk daemons/sdk
COPY daemons/browser daemons/browser
RUN pip install ./proto/python ./daemons/sdk ./daemons/browser \
 && python -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home nano \
 && mkdir -p /var/lib/nano /data/workspace && chown nano /var/lib/nano /data/workspace
USER 10001
ENV NANO_DAEMON_STATE_DIR=/var/lib/nano/state HOME=/home/nano
ENTRYPOINT ["python"]
CMD ["-m", "nano_browser"]
