# Micélio Data Hub — Conversation Sync API container (non-root, synthetic/qualified base).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src
WORKDIR /app
COPY deploy/data-hub/requirements-service.txt /tmp/requirements-service.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements-service.txt && rm /tmp/requirements-service.txt
COPY src/whatsapp_transcriber/__init__.py src/whatsapp_transcriber/parser.py /app/src/whatsapp_transcriber/
COPY src/whatsapp_transcriber/data_hub /app/src/whatsapp_transcriber/data_hub
USER 10001:10001
EXPOSE 8080
CMD ["python","-m","uvicorn","whatsapp_transcriber.data_hub.conversation_sync_api:app_from_env","--factory","--host","0.0.0.0","--port","8080","--no-access-log"]
