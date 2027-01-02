# The shell daemon: here the container itself is the sandbox. The image is
# read-only at run time, commands run as an unprivileged user, and they own
# only /space (installed software) and the workspace volume.
# Build from the repository root:
#   docker build -f deploy/docker/shell.Dockerfile -t nano/shell:0.2.0 .
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git perl xz-utils bzip2 unzip make gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY proto/python proto/python
COPY daemons/sdk daemons/sdk
COPY daemons/shell daemons/shell
RUN pip install ./proto/python ./daemons/sdk ./daemons/shell \
 && useradd --uid 10001 --create-home nano \
 && mkdir -p /var/lib/nano /data/workspace /space && chown nano /var/lib/nano /data/workspace /space
USER 10001
ENV NANO_DAEMON_STATE_DIR=/var/lib/nano/state NANO_SHELL_SANDBOX=container \
    NANO_SPACE=/space NANO_SHELL_WORKSPACE=/data/workspace
ENTRYPOINT ["python"]
CMD ["-m", "nano_shell"]
