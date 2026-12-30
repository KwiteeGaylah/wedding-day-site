FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    PORT=8000 \
    HOST=0.0.0.0

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin wedding \
 && mkdir -p /data && chown wedding /data

WORKDIR /app
COPY app/ /app/

USER wedding
EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=4).status==200 else 1)"

CMD ["python", "server.py"]
