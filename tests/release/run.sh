#!/usr/bin/env bash
# Builds the release's bundles, serves them on localhost, and builds and runs
# an app that names the platform and an integration by URL, the way a user
# would.
set -euo pipefail

repo_root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$repo_root"

roc_bin=${ROC_BIN:-roc}
task_tmp=$(mktemp -d "${TMPDIR:-/tmp}/roxum-release.XXXXXX")
server_pid=
cleanup() {
	if [[ -n "$server_pid" ]]; then kill "$server_pid" 2>/dev/null || true; fi
	rm -rf "$task_tmp"
}
trap cleanup EXIT

mkdir -p zig-out/release

# Roc allows plain HTTP only for a loopback host. The URL names the address
# the server binds: with `localhost`, Roc 2026-10-09 picks `::1` from
# /etc/hosts in a Linux container and fails without trying 127.0.0.1. The
# server starts first: the release URL the integrations' bundles name has
# its port.
# Not `python3 -m http.server`: binding, it looks up the host's name with
# `socket.getfqdn`, which can stall on a CI runner's resolver.
: >"$task_tmp/http.log"
python3 -u -c '
import functools, http.server, socketserver, sys

class Server(http.server.ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=sys.argv[1])
with Server(("127.0.0.1", 0), handler) as server:
    print(f"Serving on port {server.server_address[1]}")
    server.serve_forever()
' zig-out/release >"$task_tmp/http.log" 2>&1 &
server_pid=$!
# Waits by the clock, not a count of sleeps, which a loaded machine stretches.
port=
started=$SECONDS
while (( SECONDS - started < 30 )); do
	port=$(sed -n 's/.*port \([0-9][0-9]*\).*/\1/p' "$task_tmp/http.log" | head -n 1)
	[[ -n "$port" ]] && break
	sleep 0.1
done
if [[ -z "$port" ]]; then
	echo "the bundle server did not start within 30 s ($(python3 --version)); it printed:" >&2
	cat "$task_tmp/http.log" >&2
	exit 1
fi
echo "the bundle server started within $(( SECONDS - started )) s"

# Zig reports unquoted runtime paths, including spaces in its global cache.
cache_dir=$(zig env | sed -n 's/^ *\.global_cache_dir = "\(.*\)",$/\1/p')
ln -s "$cache_dir" "$task_tmp/zig cache"
ZIG_GLOBAL_CACHE_DIR="$task_tmp/zig cache" bash tools/musl-runtime.sh arm64musl "$task_tmp/runtime"
test -s "$task_tmp/runtime/rcrt1.o"
test -s "$task_tmp/runtime/libc.a"

# Exercise packaging with a selected compiler that differs from roc on PATH.
release_roc=$(command -v "$roc_bin")
if [[ "$release_roc" != /* ]]; then release_roc="$PWD/$release_roc"; fi
relative_tmp=$(python3 -c 'import os, sys; print(os.path.relpath(os.path.realpath(sys.argv[1])))' "$task_tmp")
mkdir -p "$task_tmp/bin" "$task_tmp/selected/child"
ln -s "$release_roc" "$task_tmp/selected/roc"
ln -s ../selected/child "$task_tmp/bin/link"
cat >"$task_tmp/bin/roc" <<'EOF'
#!/bin/sh
echo "release packaging invoked roc from PATH despite ROC_BIN" >&2
exit 1
EOF
chmod +x "$task_tmp/bin/roc"
# link/.. reaches selected/. Removing it lexically would invoke bin/roc.
ROC_BIN="./$relative_tmp/bin/link/../roc" PATH="$task_tmp/bin:$PATH" zig build release -Drelease-url="http://127.0.0.1:$port"
python3 tests/release/test_integration_size_limits.py
bundle=$(python3 -c 'import json; print(json.load(open("zig-out/release/release.json"))["platform"]["file"])')
set_header_url=$(python3 -c 'import json; print(next(item["url"] for item in json.load(open("zig-out/release/release.json"))["integrations"] if item["name"] == "roxum-set-header"))')

sed -e "s#@PLATFORM_URL@#http://127.0.0.1:$port/$bundle#" -e "s#@SET_HEADER_URL@#$set_header_url#" tests/release/app.roc.in > "$task_tmp/app.roc"
for opt in speed dev interpreter; do
	executable="$task_tmp/app-$opt"
	# Fresh caches make Roc download and verify the bundle. Roc keeps
	# downloaded packages under XDG_CACHE_HOME, apart from ROC_CACHE_DIR.
	ROC_CACHE_DIR="$task_tmp/roc-cache-$opt" XDG_CACHE_HOME="$task_tmp/xdg-cache-$opt" \
		"$roc_bin" build --opt="$opt" --output="$executable" "$task_tmp/app.roc" >/dev/null
	python3 tests/release/verify.py "$executable"
	echo "M13a bundle $opt: PASS"
done
# Each build must have fetched the bundle; a cache hit would skip the check.
downloads=$(grep -c "GET /$bundle" "$task_tmp/http.log" || true)
if [[ "$downloads" -ne 3 ]]; then
	echo "expected 3 bundle downloads, the server saw $downloads" >&2
	exit 1
fi

# Exercise the TLS listener in the packaged host with the same wire checks as
# the source-built listener. The dev cache above contains this release URL.
sed "s#../../platform/main.roc#http://127.0.0.1:$port/$bundle#" \
    tests/inbound-tls/app.roc > "$task_tmp/tls.roc"
ROC_CACHE_DIR="$task_tmp/roc-cache-dev" XDG_CACHE_HOME="$task_tmp/xdg-cache-dev" \
    "$roc_bin" build --opt=dev --output="$task_tmp/tls-server" "$task_tmp/tls.roc" >/dev/null
python3 -m venv "$task_tmp/tls-client"
"$task_tmp/tls-client/bin/python" -m pip install --disable-pip-version-check \
    --require-hashes --only-binary=:all: -r tests/http2-engine/requirements.txt
"$task_tmp/tls-client/bin/python" tests/inbound-tls/verify-host.py --standard "$task_tmp/tls-server"

# Exercise the distributed generator and the gRPC/wire/platform bundles together.
ROC_BIN="./$relative_tmp/bin/link/../roc" python3 tests/release/verify_grpc.py "http://127.0.0.1:$port" "$task_tmp/http.log"
