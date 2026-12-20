# syntax=docker/dockerfile:1
# Build context: deploy/relay
FROM golang:1.26-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd ./cmd
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/syke-relay ./cmd/syke-relay

FROM alpine:3.21
RUN apk add --no-cache ca-certificates \
    && addgroup -S -g 10001 syke \
    && adduser -S -D -H -u 10001 -G syke syke \
    && install -d -o syke -g syke -m 0750 /data
COPY --from=build /out/syke-relay /usr/local/bin/syke-relay

# PORT (not SYKE_RELAY_LISTEN) so hosts that inject PORT, like Railway, still work.
ENV SYKE_DATA_DIR=/data \
    PORT=3334 \
    GOMEMLIMIT=384MiB

USER syke
VOLUME /data
EXPOSE 3334
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO /dev/null "http://127.0.0.1:${PORT}/healthz" || exit 1
ENTRYPOINT ["/usr/local/bin/syke-relay"]
