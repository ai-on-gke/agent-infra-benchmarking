FROM golang:1.27-bookworm AS build
WORKDIR /src
COPY --from=env . .
RUN CGO_ENABLED=0 go build -o /out/swebench-loader ./cmd/benchmarking/swebench-loader

FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir google-cloud-storage

WORKDIR /app
COPY --from=build /out/swebench-loader /app/swebench-loader
COPY --from=env internal/benchmarking/swebench/trajectories/ /app/trajectories/
COPY --from=env benchmarking/swebench/offline-exclusions.txt /app/data/offline-exclusions.txt
COPY dataset-smoke.jsonl /app/data/dataset-smoke.jsonl
COPY swebench-verified.jsonl /app/data/swebench-verified.jsonl
COPY swebench-mirrored.jsonl* /app/data/
COPY run.sh /app/run.sh
RUN chmod +x /app/run.sh

ENTRYPOINT ["/app/run.sh"]
