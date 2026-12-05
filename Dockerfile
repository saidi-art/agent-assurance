FROM python:3.12-slim
WORKDIR /app
COPY api/requirements.txt api/requirements.txt
RUN pip install --no-cache-dir -r api/requirements.txt
COPY api/ api/
COPY data/attestations.json /app/data/attestations.json
ENV LEDGER_PATH=/app/data/attestations.json
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8080"]
