# Orchestrator image: runs the API (default) or a worker (see docker-compose.yml).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY *.py ./

# Don't run as root inside the container.
RUN useradd --create-home --uid 10001 app
USER app

EXPOSE 5000

# Production server: several processes, so requests aren't limited by one
# Python process. --preload imports the app once (creating tables and
# indexes a single time) before forking the workers; database and Redis
# connections are opened lazily in each process, never shared.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "4", "--threads", "4", \
     "--worker-class", "gthread", "--preload", "--timeout", "60", "app:app"]
