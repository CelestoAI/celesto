FROM golang:1.26-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN go test ./... && CGO_ENABLED=0 go build -trimpath -o /entire-ci .

FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git gosu ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 plugin
WORKDIR /app
RUN pip install --no-cache-dir celesto==0.1.17 \
    && python3 -c "from celesto import CloudComputer"
COPY --from=build /entire-ci /usr/local/bin/entire-ci
COPY runner.py ./
ENV PLUGIN_DB=/data/entire/ci.db HOME=/home/plugin
EXPOSE 8080
# Railway mounts the volume as root. Give the service its own private directory.
CMD ["sh", "-ec", "install -d -m 0700 -o plugin -g plugin /data/entire && exec gosu plugin entire-ci"]
