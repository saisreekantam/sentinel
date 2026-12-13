# Detector image: code + the champion model approved by the quality gate.
# Build from the repo root:  docker build -f sentinel/detector/Dockerfile .
FROM python:3.12-slim
ARG GIT_SHA=dev
ARG MODEL_VERSION=dev
WORKDIR /app
COPY sentinel/detector/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -u 10001 -m app
COPY sentinel/__init__.py sentinel/__init__.py
COPY sentinel/detector/__init__.py sentinel/detector/features.py sentinel/detector/model.py sentinel/detector/app.py sentinel/detector/
COPY ml/models/detector.joblib ml/models/metadata.json /app/model/
ENV GIT_SHA=$GIT_SHA MODEL_VERSION=$MODEL_VERSION PYTHONUNBUFFERED=1
LABEL org.opencontainers.image.revision=$GIT_SHA sentinel.io/model-version=$MODEL_VERSION
USER 10001
EXPOSE 8000
CMD ["uvicorn", "sentinel.detector.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
