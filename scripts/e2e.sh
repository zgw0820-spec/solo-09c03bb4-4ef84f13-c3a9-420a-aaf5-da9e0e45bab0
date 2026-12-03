#!/usr/bin/env bash
# End-to-end demo: real uvicorn + real pip against the sample wheels.
#
#   PYTHON=/path/to/python-with-pip bash scripts/e2e.sh
#
# Uses `pip install --target` so it works even where python3-venv/ensurepip is
# unavailable; the resolver and Simple-index behaviour are exactly pip's.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
DATA_DIR="${DATA_DIR:-$ROOT/.e2e-data}"
PORT="${PORT:-8099}"
BASE="http://127.0.0.1:$PORT"
DIST="$ROOT/samples/dist"
V1="$DIST/demo_pkg-1.0.0-py3-none-any.whl"
V2="$DIST/demo_pkg-2.0.0-py3-none-any.whl"
WORK="$(mktemp -d)"
PID=""

cleanup() {
  [[ -n "$PID" ]] && kill "$PID" 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

say() { printf '\n== %s ==\n' "$*"; }
sha() { sha256sum "$1" | cut -d' ' -f1; }
pip_install() {  # pip_install <target> <requirement>
  "$PY" -m pip install -q --disable-pip-version-check --no-cache-dir \
    --index-url "$BASE/simple/" --target "$1" "$2"
}
installed_version() {  # print version of the demo_pkg installed under a target
  PYTHONPATH="$1" "$PY" -c "import demo_pkg;print(demo_pkg.__version__)"
}

start_server() {
  PYPILAB_DATA_DIR="$DATA_DIR" "$PY" -m uvicorn app.main:create_app --factory \
    --host 127.0.0.1 --port "$PORT" --log-level warning &
  PID=$!
  for _ in $(seq 1 100); do
    curl -fsS "$BASE/healthz" >/dev/null 2>&1 && return 0
    sleep 0.1
  done
  echo "server failed to start" >&2
  exit 1
}

stop_server() {
  kill "$PID" 2>/dev/null || true
  wait "$PID" 2>/dev/null || true
  PID=""
}

post_wheel() {  # post_wheel <version> <sha256> <file>
  curl -fsS -X POST "$BASE/api/upload" \
    -F "project=demo-pkg" \
    -F "version=$1" \
    -F "sha256=$2" \
    -F "file=@$3;type=application/octet-stream"
  echo
}

rm -rf "$DATA_DIR"
mkdir -p "$WORK/targets"

say "sample wheels"
ls -1 "$DIST"

start_server
say "upload 1.0.0"
post_wheel 1.0.0 "$(sha "$V1")" "$V1"
say "upload 2.0.0"
post_wheel 2.0.0 "$(sha "$V2")" "$V2"

say "simple index (HTML)"
curl -fsS "$BASE/simple/demo-pkg/"

# ---------------------------------------------------------------------------
# PEP 658 / PEP 714: metadata declared in the index and served as raw bytes.
# ---------------------------------------------------------------------------
say "index declares core metadata and .metadata serves the wheel's METADATA"
check_metadata() {  # check_metadata <version> <wheel>
  local ver="$1" wheel="$2" name url expected
  name="$(basename "$wheel")"
  url="$BASE/packages/demo-pkg/$name"
  expected="$(unzip -p "$wheel" '*.dist-info/METADATA' | sha256sum | cut -d' ' -f1)"
  curl -fsS -H 'Accept: application/vnd.pypi.simple.v1+json' "$BASE/simple/demo-pkg/" \
    -o "$WORK/index.json"
  "$PY" - "$WORK/index.json" "$ver" "$expected" <<'PY'
import json, sys
index, version, expected = sys.argv[1], sys.argv[2], sys.argv[3]
body = json.load(open(index))
item = next(f for f in body["files"] if f"demo_pkg-{version}-" in f["filename"])
assert item["core-metadata"] == {"sha256": expected}, item
assert "dist-info-metadata" not in item  # legacy JSON key must not be emitted
print(f"{item['filename']}: core-metadata sha256={expected}")
PY
  curl -fsS -o "$WORK/from-index.metadata" "$url.metadata"
  cmp "$WORK/from-index.metadata" <(unzip -p "$wheel" '*.dist-info/METADATA') \
    && echo ".metadata bytes are identical to the wheel's METADATA"
  [[ "$(sha "$WORK/from-index.metadata")" == "$expected" ]] \
    || { echo "FAIL: metadata digest mismatch"; exit 1; }
  curl -fsS "$BASE/simple/demo-pkg/" | grep -q "data-core-metadata=\"sha256=$expected\"" \
    || { echo "FAIL: HTML missing data-core-metadata"; exit 1; }
}
check_metadata 1.0.0 "$V1"
check_metadata 2.0.0 "$V2"

say "pip resolves from metadata only (dry-run, no wheel download)"
rm -rf "$WORK/targets/meta"
"$PY" -m pip install -q --dry-run --report "$WORK/report.json" \
  --disable-pip-version-check --no-cache-dir \
  --index-url "$BASE/simple/" --target "$WORK/targets/meta" demo-pkg
"$PY" - "$WORK/report.json" <<'PY'
import json, sys
item = json.load(open(sys.argv[1]))["install"][0]
assert item["metadata"]["name"] == "demo-pkg", item
assert item["metadata"]["version"] == "2.0.0", item
print("dry-run resolved from .metadata:", item["metadata"]["summary"])
PY

say "pip install demo-pkg -> must select 2.0.0"
pip_install "$WORK/targets/a" demo-pkg
v="$(installed_version "$WORK/targets/a")"
echo "installed: $v"
[[ "$v" == "2.0.0" ]] || { echo "FAIL: expected 2.0.0"; exit 1; }

say "yank 2.0.0"
curl -fsS -X POST "$BASE/api/projects/demo-pkg/2.0.0/yank" \
  -H 'content-type: application/json' \
  -d '{"reason":"bad build, use 1.0.0"}'
echo

say "pip install demo-pkg -> must fall back to 1.0.0"
pip_install "$WORK/targets/b" demo-pkg
v="$(installed_version "$WORK/targets/b")"
echo "installed: $v"
[[ "$v" == "1.0.0" ]] || { echo "FAIL: expected 1.0.0"; exit 1; }

say "pip install demo-pkg==2.0.0 -> exact pin still installs the yanked build"
pip_install "$WORK/targets/c" 'demo-pkg==2.0.0'
v="$(installed_version "$WORK/targets/c")"
echo "installed: $v"
[[ "$v" == "2.0.0" ]] || { echo "FAIL: expected 2.0.0"; exit 1; }

say "restart server; yank state and old links must survive"
stop_server
start_server
curl -fsS "$BASE/api/projects/demo-pkg" | "$PY" -m json.tool
curl -fsS "$BASE/simple/demo-pkg/" | grep 2.0.0
curl -fsS -o "$WORK/redownload.whl" "$BASE/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl"
echo "sha256: $(sha "$WORK/redownload.whl") (original $(sha "$V2"))"
cmp "$WORK/redownload.whl" "$V2" && echo "redownloaded file is byte-identical"

say "upload arriving after a yank: yank 1.0.0 first, then upload it"
stop_server
rm -rf "$DATA_DIR"
start_server
curl -fsS -X POST "$BASE/api/projects/demo-pkg/1.0.0/yank" \
  -H 'content-type: application/json' -d '{"reason":"release cancelled"}'
echo
post_wheel 1.0.0 "$(sha "$V1")" "$V1"
curl -fsS "$BASE/simple/demo-pkg/" | tee "$WORK/index-late-yank.html"

say "pip install demo-pkg -> all versions yanked, selection must fail"
if pip_install "$WORK/targets/d" demo-pkg; then
  echo "FAIL: pip selected a yanked version"
  exit 1
else
  echo "expected: pip refused to select a yanked version"
fi

say "pip install demo-pkg==1.0.0 -> exact pin still works"
pip_install "$WORK/targets/d2" 'demo-pkg==1.0.0'
v="$(installed_version "$WORK/targets/d2")"
echo "installed: $v"
[[ "$v" == "1.0.0" ]] || { echo "FAIL: expected 1.0.0"; exit 1; }

say "re-upload of an already published file"
echo "same content:"
post_wheel 1.0.0 "$(sha "$V1")" "$V1"

# ---------------------------------------------------------------------------
# True mid-flight yank: stream a large wheel slowly while yanking the version.
# ---------------------------------------------------------------------------
say "upload in flight while yank arrives"
stop_server
rm -rf "$DATA_DIR"
start_server
PADDED="$WORK/padded-demo-pkg-1.0.0-py3-none-any.whl"
"$PY" - "$V1" "$PADDED" <<'PY'
import os, sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
    for info in zin.infolist():
        zout.writestr(info.filename, zin.read(info.filename))
    # Incompressible payload, otherwise the "slow" body is tiny and lands first.
    zout.writestr("demo_pkg/_padding.bin", os.urandom(1024 * 1024))
PY
# Keep the canonical wheel filename so it is a valid upload for 1.0.0.
cp "$PADDED" "$WORK/demo_pkg-1.0.0-py3-none-any.whl"
PADDED="$WORK/demo_pkg-1.0.0-py3-none-any.whl"
echo "padded wheel: $(stat -c %s "$PADDED") bytes, sha256 $(sha "$PADDED")"

curl -fsS -X POST "$BASE/api/upload" \
  -F "project=demo-pkg" -F "version=1.0.0" -F "sha256=$(sha "$PADDED")" \
  -F "file=@$PADDED;type=application/octet-stream" \
  --limit-rate 192k --output "$WORK/upload-response.json" &
UPLOAD_PID=$!
sleep 1
curl -fsS -X POST "$BASE/api/projects/demo-pkg/1.0.0/yank" \
  -H 'content-type: application/json' -d '{"reason":"yanked while uploading"}'
echo
wait "$UPLOAD_PID"
echo "upload response:"
cat "$WORK/upload-response.json"; echo
"$PY" - "$WORK/upload-response.json" <<'PY'
import json, sys
body = json.load(open(sys.argv[1]))
assert body["created"] is True, body
assert body["version_yanked"] is True, body
print("late-arriving wheel is published with the yank flag")
PY
curl -fsS "$BASE/simple/demo-pkg/" | grep -o 'data-yanked="[^"]*"'

say "pip install demo-pkg==1.0.0 (mid-flight yank, exact pin)"
pip_install "$WORK/targets/e" 'demo-pkg==1.0.0'
v="$(installed_version "$WORK/targets/e")"
echo "installed: $v"
[[ "$v" == "1.0.0" ]] || { echo "FAIL: expected 1.0.0"; exit 1; }

# ---------------------------------------------------------------------------
# Old data volume: wheels published before PEP 658 have no metadata on disk.
# Simulate it by uploading, then stripping metadata from state.json + sidecars.
# ---------------------------------------------------------------------------
say "old volume: wheels already published, no metadata sidecars"
stop_server
rm -rf "$DATA_DIR"
start_server
post_wheel 1.0.0 "$(sha "$V1")" "$V1"
stop_server
"$PY" - "$DATA_DIR" <<'PY'
import json, pathlib, sys
data = pathlib.Path(sys.argv[1])
state = json.loads((data / "state.json").read_text())
for project in state["projects"].values():
    for version in project["versions"].values():
        for entry in version["files"].values():
            entry.pop("metadata", None)
(data / "state.json").write_text(json.dumps(state))
for sidecar in (data / "metadata").rglob("*.metadata"):
    sidecar.unlink()
print("stripped metadata declarations and sidecars (no re-upload)")
PY
start_server
curl -fsS -H 'Accept: application/vnd.pypi.simple.v1+json' "$BASE/simple/demo-pkg/" \
  > "$WORK/legacy-after.json"
"$PY" - "$WORK/legacy-after.json" <<'PY'
import json, sys
item = json.load(open(sys.argv[1]))["files"][0]
assert item["core-metadata"]["sha256"], item
print("after restart: startup sweep restored the declaration without re-upload")
PY
curl -fsS -o "$WORK/legacy.whl" "$BASE/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"
cmp "$WORK/legacy.whl" "$V1" && echo "legacy wheel still downloads byte-identically"
check_metadata 1.0.0 "$V1"
curl -fsS -X POST "$BASE/api/metadata/reindex" | "$PY" -m json.tool
echo "explicit reindex is a no-op: everything already has metadata"

# ---------------------------------------------------------------------------
# Extraction failure and recovery, using the PYPILAB_METADATA_EXTRACTION_FAULT
# switch: with it set, sidecar writes fail.  The wheel must still upload and
# download, the index must omit the declaration; after restarting without the
# fault the startup sweep heals it with no re-upload.
# ---------------------------------------------------------------------------
say "extraction failure: wheel published and downloadable, metadata undeclared"
stop_server
rm -rf "$DATA_DIR"
export PYPILAB_METADATA_EXTRACTION_FAULT=1
start_server
unset PYPILAB_METADATA_EXTRACTION_FAULT
post_wheel 1.0.0 "$(sha "$V1")" "$V1"
curl -fsS -H 'Accept: application/vnd.pypi.simple.v1+json' "$BASE/simple/demo-pkg/" \
  > "$WORK/fault-index.json"
"$PY" - "$WORK/fault-index.json" <<'PY'
import json, sys
item = json.load(open(sys.argv[1]))["files"][0]
assert "core-metadata" not in item, item
print("index omits core-metadata while extraction fails")
PY
curl -fsS "$BASE/simple/demo-pkg/" | grep -q data-core-metadata \
  && { echo "FAIL: HTML must not advertise metadata"; exit 1; } \
  || echo "HTML omits data-core-metadata"
curl -fsS -o "$WORK/fault.whl" "$BASE/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"
cmp "$WORK/fault.whl" "$V1" && echo "wheel downloadable and byte-identical during the fault"
code="$(curl -s -o /dev/null -w '%{http_code}' \
  "$BASE/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl.metadata")"
[[ "$code" == "404" ]] || { echo "FAIL: undeclared metadata gave $code"; exit 1; }
echo ".metadata returns 404 while undeclared"

say "recovery: restart without the fault, startup sweep restores the declaration"
stop_server
start_server
check_metadata 1.0.0 "$V1"
echo "recovered without re-uploading the wheel"

say "e2e complete"
