#!/usr/bin/env bash
# Try-run against an already running service (Docker Compose or local uvicorn):
#
#   docker compose up --build -d
#   bash scripts/api-demo.sh
#
# BASE_URL default matches docker-compose's published port.
set -euo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8080}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
V1="$ROOT/samples/dist/demo_pkg-1.0.0-py3-none-any.whl"
V2="$ROOT/samples/dist/demo_pkg-2.0.0-py3-none-any.whl"
PY="${PYTHON:-python3}"

say() { printf '\n== %s ==\n' "$*"; }
sha() { sha256sum "$1" | cut -d' ' -f1; }
post() {  # post <version> <wheel>
  curl -fsS -X POST "$BASE/api/upload" \
    -F "project=demo-pkg" -F "version=$1" -F "sha256=$(sha "$2")" \
    -F "file=@$2;type=application/octet-stream"
  echo
}

say "health"
curl -fsS "$BASE/healthz"; echo

say "upload 1.0.0 (already-published wheels re-upload idempotently)"
post 1.0.0 "$V1"

say "upload 2.0.0"
post 2.0.0 "$V2"

say "JSON index: PEP 714 core-metadata declaration"
curl -fsS -H 'Accept: application/vnd.pypi.simple.v1+json' \
  "$BASE/simple/demo-pkg/" | "$PY" -c '
import json, sys
for f in json.load(sys.stdin)["files"]:
    print(f["filename"], "->", f.get("core-metadata"))
'

say "HTML index: data-core-metadata + legacy alias"
curl -fsS "$BASE/simple/demo-pkg/" | grep -o 'data-core-metadata="[^"]*"'

say "metadata bytes are the wheel METADATA, byte for byte"
for wheel in "$V1" "$V2"; do
  name="$(basename "$wheel")"
  curl -fsS -o /tmp/served.metadata "$BASE/packages/demo-pkg/$name.metadata"
  cmp /tmp/served.metadata <(unzip -p "$wheel" '*.dist-info/METADATA') \
    && echo "$name: identical, sha256 $(sha /tmp/served.metadata)"
done

say "pip resolves from metadata only (dry-run downloads no wheel)"
rm -rf /tmp/api-demo-target
"$PY" -m pip install -q --dry-run --report /tmp/api-demo-report.json \
  --disable-pip-version-check --no-cache-dir \
  --index-url "$BASE/simple/" --target /tmp/api-demo-target demo-pkg
"$PY" -c '
import json
item = json.load(open("/tmp/api-demo-report.json"))["install"][0]
print("resolved", item["metadata"]["name"], item["metadata"]["version"],
      "from", item["download_info"]["url"] + ".metadata")
'

say "pip install (real download + install)"
rm -rf /tmp/api-demo-real
"$PY" -m pip install -q --disable-pip-version-check --no-cache-dir \
  --index-url "$BASE/simple/" --target /tmp/api-demo-real demo-pkg
PYTHONPATH=/tmp/api-demo-real "$PY" -c 'import demo_pkg; print("installed", demo_pkg.__version__)'

say "hit the metadata URL pip uses; 404 means 'not declared' (never a 500)"
name="$(basename "$V1")"
echo "GET /packages/demo-pkg/$name.metadata -> $(curl -s -o /dev/null -w '%{http_code}' "$BASE/packages/demo-pkg/$name.metadata")"

say "reindex retries any file still missing metadata (safe to call anytime)"
curl -fsS -X POST "$BASE/api/metadata/reindex"; echo
