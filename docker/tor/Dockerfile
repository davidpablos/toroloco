# syntax=docker/dockerfile:1.7

FROM alpine:3.21

RUN apk add --no-cache tor \
    && mkdir -p /var/lib/tor /tmp/tor \
    && chown -R tor:tor /var/lib/tor /tmp/tor \
    && chmod 700 /var/lib/tor

COPY --chmod=0755 docker/tor/entrypoint.sh /usr/local/bin/tor-entrypoint.sh

USER tor

EXPOSE 9050 9051

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=6 \
    CMD nc -z 127.0.0.1 9050 && nc -z 127.0.0.1 9051 || exit 1

ENTRYPOINT ["/usr/local/bin/tor-entrypoint.sh"]
