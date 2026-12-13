FROM docker.io/library/python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY radio_archive/ radio_archive/

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    LIBRARY_DIR=/library \
    HOST=0.0.0.0 \
    PORT=8080 \
    TZ=Europe/Prague

EXPOSE 8080
STOPSIGNAL SIGTERM
CMD ["python", "-m", "radio_archive"]
