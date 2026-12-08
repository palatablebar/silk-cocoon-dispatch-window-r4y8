FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    SILK_HOST=0.0.0.0 \
    SILK_PORT=8000

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY docs ./docs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

EXPOSE 8000

CMD ["python3", "-m", "silk_cocoon_recall.server"]
