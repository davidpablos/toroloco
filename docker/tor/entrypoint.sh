#!/bin/sh
set -eu

CONTROL_PASSWORD="${TOR_CONTROL_PASSWORD:-toroloco_dev_change_me}"
DATA_DIR="/tmp/tor-data"
TORRC_PATH="/tmp/torrc"

mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR"

# Generate salted Tor control password hash at container startup
HASHED_PW="$(tor --hash-password "$CONTROL_PASSWORD" | grep '^16:' | tail -n 1)"

cat > "$TORRC_PATH" <<EOF
DataDirectory $DATA_DIR
SocksPort 0.0.0.0:9050 IsolateClientAddr IsolateDestAddr IsolateDestPort
ControlPort 0.0.0.0:9051
HashedControlPassword $HASHED_PW
CookieAuthentication 0
AvoidDiskWrites 1
SafeLogging 1
Log notice stdout
# Never act as a Tor relay or exit node
ORPort 0
ExitPolicy reject *:*
EOF

exec tor -f "$TORRC_PATH"
