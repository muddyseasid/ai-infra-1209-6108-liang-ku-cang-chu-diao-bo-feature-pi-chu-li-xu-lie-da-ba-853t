FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    GRAIN_SILO_DB_PATH=/app/data/grain_silo_feats.sqlite3 \
    GRAIN_SILO_AUDIT_DIR=/app/data/audit_frames

COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests
COPY src ./src
COPY docs ./docs
COPY README.md pyproject.toml requirements.txt ./

RUN mkdir -p /app/data/audit_frames

EXPOSE 8000

CMD ["python3", "-m", "grain_silo_feats.server", "--host", "0.0.0.0", "--port", "8000"]
