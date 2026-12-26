# One image for the website and the worker. A cloud host runs it twice:
#   web:     the default command; it listens on $PORT
#   worker:  celery -A app.tasks worker --beat --schedule /tmp/celerybeat --concurrency 2   (exactly one)
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.23 /uv /bin/uv
WORKDIR /srv
ENV PATH=/srv/.venv/bin:$PATH PYTHONUNBUFFERED=1 LANGSMITH_TRACING=false
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY . .
RUN uv sync --locked --no-dev && useradd --system assistant
USER assistant
CMD ["sh", "-c", "python -m app.setup_db && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
