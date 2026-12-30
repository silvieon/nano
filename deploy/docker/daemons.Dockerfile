# All Python tool daemons in one image; pick one with the module argument:
#   docker run nano/daemons:0.2.0 -m nano_fs
# Build from the repository root:
#   docker build -f deploy/docker/daemons.Dockerfile -t nano/daemons:0.2.0 .
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY proto/python proto/python
COPY daemons daemons
COPY orchestrator orchestrator
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client && rm -rf /var/lib/apt/lists/*
RUN pip install \
      ./proto/python \
      ./daemons/sdk \
      "./daemons/filesystem[sftp]" \
      ./daemons/web-search \
      ./daemons/document \
      ./daemons/codegen \
      ./daemons/pronsole \
      ./daemons/memory \
      ./daemons/network \
      ./daemons/printing \
      ./orchestrator \
      ./daemons/agents \
      ./daemons/schedule \
      ./daemons/servers \
 && useradd --uid 10001 --create-home nano \
 && mkdir -p /var/lib/nano /data/workspace && chown nano /var/lib/nano /data/workspace
USER 10001
ENV NANO_DAEMON_STATE_DIR=/var/lib/nano/state
ENTRYPOINT ["python"]
CMD ["-m", "nano_document"]
