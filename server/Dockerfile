# M.O.M server: CPU only, no model inside. Speech recognition and the minutes model are endpoints set by environment variables.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl tini ca-certificates && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
WORKDIR /app
COPY mom /app/mom
COPY tools /app/tools
COPY tests /app/tests
COPY static /opt/mom_static
COPY healthcheck.py entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh && mkdir -p /mom /recordings && chmod 777 /mom
ENV MOM_HOME=/mom MOM_DATA=/mom/data PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1 HOME=/tmp \
    MOM_FFMPEG=/usr/bin/ffmpeg MOM_LLM_LOCAL_FALLBACK=0 MOM_LLM=/models/none MOM_PORT=8970
EXPOSE 8970
HEALTHCHECK --interval=30s --timeout=15s --start-period=40s --retries=3 CMD ["python", "/app/healthcheck.py"]
ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
