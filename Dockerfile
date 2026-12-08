FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PREPREG_DB_PATH=/app/data/prepreg_recall.sqlite3 \
    PREPREG_LEDGER_EXPORT_PATH=/app/data/ledger_snapshot.json

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "resin_prepreg_recall.cli", "serve", "--host", "0.0.0.0", "--port", "8000"]
