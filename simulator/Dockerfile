# Device simulator. Device state lives in memory, so run exactly one.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY fake_server.py .

RUN useradd --create-home --uid 10001 app
USER app

EXPOSE 5001
CMD ["python", "fake_server.py"]
