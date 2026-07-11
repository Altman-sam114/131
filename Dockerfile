FROM k8s-codex-runner:latest

WORKDIR /app
COPY app ./app
COPY web ./web
COPY run.py ./run.py

ENV CODEX_CLUSTER_HOST=0.0.0.0 \
    CODEX_CLUSTER_PORT=8080 \
    CODEX_CLUSTER_MODE=kubectl \
    CODEX_CLUSTER_DATA_DIR=/data

EXPOSE 8080
CMD ["python", "run.py"]
