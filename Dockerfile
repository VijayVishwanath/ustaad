# Ustaad gateway and web app in one container. Built by Cloud Build when deploying with
#   gcloud run deploy ustaad --source .
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    USTAAD_HOST=0.0.0.0

WORKDIR /app

COPY requirements.txt .
RUN pip install --only-binary :all: -r requirements.txt

COPY server.py .
COPY web ./web
COPY data ./data

# The server listens on $PORT (set by Cloud Run) or 8000. The API key comes from the GEMINI_API_KEY
# environment variable of the service, never from the image.
EXPOSE 8080
CMD ["python", "server.py"]
