FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8080

# pdftotext reads uploaded nutrition PDFs (Subway); tzdata lets TIMEZONE decide when a day starts
RUN apk add --no-cache poppler-utils tzdata

WORKDIR /app
COPY calorify_server ./calorify_server

RUN adduser -D -u 10001 app && mkdir -p /data && chown 10001:10001 /data
USER 10001

EXPOSE 8080
VOLUME ["/data"]
CMD ["python", "-m", "calorify_server", "serve"]
