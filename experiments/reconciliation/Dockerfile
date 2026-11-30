# Synthetic image qualification only; verify pinned manifest on both architectures before deployment.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src:/app/evidence
WORKDIR /app/evidence
COPY experiments/reconciliation/requirements-service.txt /tmp/requirements-service.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements-service.txt && rm /tmp/requirements-service.txt
COPY src/whatsapp_transcriber/__init__.py src/whatsapp_transcriber/parser.py /app/src/whatsapp_transcriber/
COPY experiments/reconciliation/reconciliation_spike.py experiments/reconciliation/windowed_reconciliation.py experiments/reconciliation/ledger_spike.py experiments/reconciliation/extraction_cache_spike.py experiments/reconciliation/native_extraction.py experiments/reconciliation/materialized_state.py experiments/reconciliation/postgres_journal.py experiments/reconciliation/delta_artifact.py experiments/reconciliation/evidence_api.py /app/evidence/
USER 10001:10001
EXPOSE 8080
CMD ["python","-m","uvicorn","evidence_api:from_env","--factory","--host","0.0.0.0","--port","8080","--no-access-log"]
