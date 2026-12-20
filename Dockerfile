FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MOTIVA_HOST=0.0.0.0 \
    MOTIVA_PORT=8787 \
    MOTIVA_DB_PATH=/data/motiva.sqlite3

WORKDIR /opt/motiva/app

RUN addgroup --system motiva && adduser --system --ingroup motiva motiva \
    && mkdir -p /data \
    && chown motiva:motiva /data

COPY app/server.py app/navigation.py app/integration.py app/vda5050.py app/dispatch.py app/traffic.py app/charging.py app/queueing.py app/analytics.py app/shift_lab.py app/index.html app/shift-lab.html app/pilot.py app/order_lab.py app/pilot.html ./
COPY app/facility_lab.py app/facility-lab.html ./

USER motiva
VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8787/api/health', timeout=3)"

CMD ["python", "server.py"]
