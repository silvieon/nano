# nano-api: headless HTTP/JSON + SSE gateway (planner + runtime client).
# Build from the repository root:
#   docker build -f deploy/docker/api.Dockerfile -t nano/api:0.2.0 .
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY proto/python proto/python
COPY orchestrator orchestrator
RUN pip install ./proto/python "./orchestrator[api]" \
 && useradd --uid 10001 --create-home nano
USER 10001
ENV NANO_API_ADDR=0.0.0.0:8080 NANO_RUNTIME_ADDR=runtime:50050
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status == 200 else 1)"
ENTRYPOINT ["nano-api"]
