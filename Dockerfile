FROM python:3.13-slim
LABEL org.opencontainers.image.source=https://github.com/acu2013/pretrip-advisor
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pretrip ./pretrip
COPY config.yaml .
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data CONFIG_PATH=/app/config.yaml TZ=America/Chicago
EXPOSE 8080
CMD ["python", "-m", "pretrip.app"]
