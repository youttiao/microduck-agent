#!/bin/sh
# Run the agent against a real, local copy of the website, over HTTPS.
#
#     sh tools/run_e2e.sh
#
# It starts the site's own server on a throwaway database with a self-signed
# certificate, runs the agent's real client against it, and tears the whole
# thing down. The site's data directory is never touched: the server gets
# DB_PATH pointing at a temporary file.
#
# Nothing here reaches the internet and nothing here touches the deployed
# site. The certificate is self-signed and the agent is told to trust it
# through SSL_CERT_FILE, which is the ordinary way to point a Python client
# at a certificate that is not from a CA.

set -eu

HERE="$(cd "$(dirname "$0")/.." && pwd)"
PLATFORM="${MD_PLATFORM:-$(cd "$HERE/.." && pwd)/microduck-platform}"
WORK="$(mktemp -d)"

# A port nobody is using, so the script can be run twice in a row without
# tripping over the last run's server.
PORT="${MD_E2E_PORT:-$(python3 - <<'PY'
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PY
)}"

cleanup() {
	if [ -n "${SERVER_PID:-}" ]; then
		kill "$SERVER_PID" 2>/dev/null || true
		wait "$SERVER_PID" 2>/dev/null || true
	fi
	rm -rf "$WORK"
}
trap cleanup EXIT

if [ ! -d "$PLATFORM/app" ]; then
	echo "cannot find the website at $PLATFORM — set MD_PLATFORM" >&2
	exit 1
fi
PY="$PLATFORM/.venv/bin/python"
if [ ! -x "$PY" ]; then
	PY="$(command -v python3)"
fi

echo "==> a certificate for localhost"
openssl req -x509 -newkey rsa:2048 -nodes \
	-keyout "$WORK/key.pem" -out "$WORK/cert.pem" \
	-days 1 -subj "/CN=localhost" \
	-addext "subjectAltName=DNS:localhost,IP:127.0.0.1" >/dev/null 2>&1

echo "==> the website, on a throwaway database"
# The server AND the test script must point at the SAME database: the
# script mints the robot and reads the result, and the server is what
# writes them.
export DB_PATH="$WORK/platform.db"
export HF_TOKEN=""
export SITE_ORIGIN="https://localhost:$PORT"
"$PY" -m uvicorn app.main:app \
	--host 127.0.0.1 --port "$PORT" \
	--ssl-keyfile "$WORK/key.pem" --ssl-certfile "$WORK/cert.pem" \
	--app-dir "$PLATFORM" >"$WORK/server.log" 2>&1 &
SERVER_PID=$!

printf '    waiting for it '
i=0
while [ "$i" -lt 60 ]; do
	if curl -ksS -m 2 "https://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
		echo " up"
		break
	fi
	i=$((i + 1))
	sleep 0.5
	printf '.'
done
if [ "$i" -ge 60 ]; then
	echo
	echo "the server did not come up:" >&2
	tail -20 "$WORK/server.log" >&2
	exit 1
fi

echo "==> the agent, for real"
MD_PLATFORM="$PLATFORM" \
MD_SITE_BASE="https://localhost:$PORT" \
SSL_CERT_FILE="$WORK/cert.pem" \
	"$PY" "$HERE/tools/e2e_against_site.py"
STATUS=$?

echo
echo "==> the server's own log"
tail -5 "$WORK/server.log"
exit "$STATUS"
