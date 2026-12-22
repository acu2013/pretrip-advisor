FROM python:3.13-slim
LABEL org.opencontainers.image.source=https://github.com/acu2013/pretrip-advisor
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pretrip ./pretrip
COPY config.yaml VERSION ./
# Commit the image was built from, shown in the page footer. The GitHub
# Actions build passes it; a local build can add --build-arg GIT_SHA=$(git rev-parse HEAD).
ARG GIT_SHA=""
ENV GIT_SHA=$GIT_SHA
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data CONFIG_PATH=/app/config.yaml TZ=America/Chicago
EXPOSE 8080 8081
CMD ["python", "-m", "pretrip.app"]
