from __future__ import annotations

import hashlib
import io
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "samples" / "dist"
V1 = SAMPLE_DIR / "demo_pkg-1.0.0-py3-none-any.whl"
V2 = SAMPLE_DIR / "demo_pkg-2.0.0-py3-none-any.whl"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def upload(
    client: TestClient,
    path: Path,
    *,
    project: str = "demo-pkg",
    version: str | None = None,
    declared: str | None = None,
    filename: str | None = None,
):
    data = path.read_bytes()
    if version is None:
        version = re.search(r"-(\d+\.\d+\.\d+)-py3", path.name).group(1)
    return client.post(
        "/api/upload",
        data={
            "project": project,
            "version": version,
            "sha256": declared or sha256(data),
        },
        files={"file": (filename or path.name, data, "application/octet-stream")},
    )


def anchors(html: str) -> list[tuple[str, str | None]]:
    return re.findall(
        r'<a href="([^"]+)"((?: data-(?:yanked|core-metadata|dist-info-metadata)="[^"]*")*)>'
        r"([^<]+)</a>",
        html,
    )


def anchor_yanked(attrs: str) -> str | None:
    match = re.search(r'data-yanked="([^"]*)"', attrs)
    return match.group(1) if match else None


@pytest.fixture()
def client(tmp_path):
    return TestClient(create_app(data_dir=tmp_path, token=None))


@pytest.fixture()
def v1_bytes() -> bytes:
    return V1.read_bytes()


def test_simple_index_links_carry_sha256(client, v1_bytes):
    res = upload(client, V1)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["sha256"] == sha256(v1_bytes)

    html = client.get("/simple/demo-pkg/").text
    hrefs = re.findall(r'<a href="([^"]+)"', html)
    assert len(hrefs) == 1
    assert f"#sha256={sha256(v1_bytes)}" in hrefs[0]

    json_body = client.get(
        "/simple/demo-pkg/", headers={"Accept": "application/vnd.pypi.simple.v1+json"}
    ).json()
    assert json_body["files"][0]["hashes"]["sha256"] == sha256(v1_bytes)


def test_checksum_mismatch_is_not_indexed(client, v1_bytes):
    res = upload(client, V1, declared="0" * 64)
    assert res.status_code == 400
    assert "sha256 mismatch" in res.text
    assert client.get("/simple/demo-pkg/").status_code == 404
    # No blob leaked into the published tree.
    assert not list((client.app.state.store.blobs_dir).rglob("*.whl"))


def test_wheel_identity_must_match_form(client):
    res = upload(client, V1, project="other-pkg")
    assert res.status_code == 400
    assert client.get("/simple/other-pkg/").status_code == 404

    res = upload(client, V1, version="9.9.9")
    assert res.status_code == 400


def test_reupload_same_content_is_idempotent_different_content_conflicts(client, v1_bytes):
    assert upload(client, V1).status_code == 201
    again = upload(client, V1)
    assert again.status_code == 200
    assert again.json()["created"] is False

    # Same filename, different bytes (re-zipped): must be rejected.
    buf = io.BytesIO()
    with zipfile.ZipFile(V1) as src, zipfile.ZipFile(buf, "w") as dst:
        for name in src.namelist():
            info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
            dst.writestr(info, src.read(name))
    altered = buf.getvalue()
    assert sha256(altered) != sha256(v1_bytes)
    res = upload(client, V1, declared=sha256(altered))
    # Payload still contains the original wheel bytes; simulate by raw call.
    res = client.post(
        "/api/upload",
        data={"project": "demo-pkg", "version": "1.0.0", "sha256": sha256(altered)},
        files={"file": (V1.name, altered, "application/octet-stream")},
    )
    assert res.status_code == 409


def test_yank_hides_from_selection_but_exact_pin_works(client):
    assert upload(client, V1).status_code == 201
    assert upload(client, V2).status_code == 201

    yank = client.post("/api/projects/demo-pkg/2.0.0/yank", json={"reason": "bad build"})
    assert yank.status_code == 200
    assert yank.json()["yanked"] is True

    html = client.get("/simple/demo-pkg/").text
    lines = anchors(html)
    assert len(lines) == 2
    yanked = [x for x in lines if anchor_yanked(x[1])]
    assert len(yanked) == 1
    assert anchor_yanked(yanked[0][1]) == "bad build"
    assert "demo_pkg-2.0.0-py3-none-any.whl" in yanked[0][2]

    # The file itself is still downloadable, with the same checksum.
    res = client.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.headers["x-checksum-sha256"] == sha256(V2.read_bytes())


def test_yank_during_upload_marks_late_arrival(client, monkeypatch, v1_bytes):
    """Simulate a yank that lands while the upload body is still streaming."""
    store = client.app.state.store
    real_commit = store.commit_upload
    seen = {}

    def commit_after_yank(**kwargs):
        # Yank happens "mid-flight", before the upload is published.
        store.yank(
            normalized="demo-pkg",
            display_name="demo-pkg",
            version="1.0.0",
            reason="upload interrupted the release",
        )
        result = real_commit(**kwargs)
        seen.update(result.__dict__)
        return result

    monkeypatch.setattr(store, "commit_upload", commit_after_yank)
    res = upload(client, V1)
    assert res.status_code == 201
    assert res.json()["version_yanked"] is True
    assert seen["version_yanked"] is True

    html = client.get("/simple/demo-pkg/").text
    assert 'data-yanked="upload interrupted the release"' in html
    assert "demo_pkg-1.0.0-py3-none-any.whl" in html

    monkeypatch.setattr(store, "commit_upload", real_commit)
    # A re-upload of the same file after the fact reports the yanked state too.
    again = upload(client, V1)
    assert again.status_code == 200
    assert again.json()["version_yanked"] is True


def test_yank_before_any_upload_tombstones_future_version(client):
    res = client.post("/api/projects/demo-pkg/1.0.0/yank", json={"reason": "do not ship"})
    assert res.status_code == 200
    assert res.json()["files"] == []
    assert res.json()["yanked"] is True
    # Empty tombstone is invisible in the public index.
    assert client.get("/simple/demo-pkg/").status_code == 404
    assert client.get("/simple/").text.count("<a href=") == 0

    late = upload(client, V1)
    assert late.status_code == 201
    assert late.json()["version_yanked"] is True
    html = client.get("/simple/demo-pkg/").text
    assert 'data-yanked="do not ship"' in html


def test_restart_preserves_yank_and_old_links(tmp_path):
    first = TestClient(create_app(data_dir=tmp_path))
    assert upload(first, V1).status_code == 201
    assert upload(first, V2).status_code == 201
    assert first.post("/api/projects/demo-pkg/2.0.0/yank", json={}).status_code == 200

    second = TestClient(create_app(data_dir=tmp_path))
    html = second.get("/simple/demo-pkg/").text
    assert 'data-yanked' in html
    res = second.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.content == V2.read_bytes()
    assert res.headers["x-checksum-sha256"] == sha256(V2.read_bytes())

    # Same-content re-upload after restart is still idempotent.
    again = upload(second, V2)
    assert again.status_code == 200
    assert again.json()["created"] is False


def test_token_protects_writes(tmp_path):
    client = TestClient(create_app(data_dir=tmp_path, token="s3cret"))
    res = upload(client, V1)
    assert res.status_code == 403
    res = client.post(
        "/api/upload",
        headers={"X-API-Token": "s3cret"},
        data={"project": "demo-pkg", "version": "1.0.0", "sha256": sha256(V1.read_bytes())},
        files={"file": (V1.name, V1.read_bytes(), "application/octet-stream")},
    )
    assert res.status_code == 201
    # Reads stay open.
    assert client.get("/simple/demo-pkg/").status_code == 200


def test_rejected_upload_leaves_no_staging_files(tmp_path):
    client = TestClient(create_app(data_dir=tmp_path))
    upload(client, V1, declared="0" * 64)
    store = client.app.state.store
    assert list(store.tmp_dir.iterdir()) == []
    assert list(store.blobs_dir.rglob("*")) == []


def test_missing_project_is_404_and_index_is_well_formed(client):
    assert client.get("/simple/nope/").status_code == 404
    index = client.get("/simple/").text
    assert 'meta name="pypi:repository-version"' in index


def test_download_after_yank_still_served(client):
    assert upload(client, V2).status_code == 201
    assert client.post("/api/projects/demo-pkg/2.0.0/yank", json={}).status_code == 200
    res = client.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.content == V2.read_bytes()
    assert res.headers["etag"] == f'"sha256={sha256(V2.read_bytes())}"'


# ---------------------------------------------------------------------------
# PEP 658 / PEP 714: core metadata on the Simple API
# ---------------------------------------------------------------------------


def wheel_metadata_bytes(path: Path) -> bytes:
    with zipfile.ZipFile(path) as zf:
        names = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
    assert len(names) == 1
    return zipfile.ZipFile(path).read(names[0])


def simple_json(client, project: str = "demo-pkg"):
    return client.get(
        f"/simple/{project}/", headers={"Accept": "application/vnd.pypi.simple.v1+json"}
    ).json()


def test_upload_declares_and_serves_raw_metadata(client):
    assert upload(client, V1).status_code == 201
    raw = wheel_metadata_bytes(V1)
    expected = sha256(raw)

    item = simple_json(client)["files"][0]
    assert item["core-metadata"] == {"sha256": expected}
    assert "dist-info-metadata" not in item  # legacy JSON key is not emitted
    assert item["hashes"]["sha256"] == sha256(V1.read_bytes())

    # The sidecar URL is the wheel URL plus ".metadata", byte-for-byte METADATA.
    url = item["url"] + ".metadata"
    res = client.get(url)
    assert res.status_code == 200
    assert res.content == raw
    assert res.headers["x-checksum-sha256"] == expected

    html = client.get("/simple/demo-pkg/").text
    m = re.search(r'<a href="([^"]+)"(.*?)>', html)
    assert "data-core-metadata" in m.group(2)
    assert f'data-core-metadata="sha256={expected}"' in m.group(2)
    # PEP 714 allows the legacy alias; when emitted it must match.
    assert f'data-dist-info-metadata="sha256={expected}"' in m.group(2)


def test_metadata_sha256_matches_bytes_and_wheel_untouched(client):
    assert upload(client, V1).status_code == 201
    item = simple_json(client)["files"][0]
    raw = client.get(item["url"] + ".metadata").content
    assert sha256(raw) == item["core-metadata"]["sha256"]
    # Downloading metadata must not alter the wheel or its checksum.
    wheel = client.get(item["url"])
    assert wheel.content == V1.read_bytes()


def test_metadata_survives_restart_without_opening_wheel(tmp_path, monkeypatch):
    first = TestClient(create_app(data_dir=tmp_path))
    assert upload(first, V1).status_code == 201
    declared = simple_json(first)["files"][0]["core-metadata"]
    path = first.app.state.store.metadata_path("demo-pkg", V1.name)
    assert path.is_file()

    # Prove the read path does not touch the archive: make the blob unreadable
    # to zipfile during the second process's lifetime.
    import zipfile as _zipfile

    expected = wheel_metadata_bytes(V1)

    def boom(*args, **kwargs):
        raise AssertionError("metadata query must not open the wheel")

    second = TestClient(create_app(data_dir=tmp_path))
    monkeypatch.setattr(_zipfile, "ZipFile", boom)
    item = simple_json(second)["files"][0]
    assert item["core-metadata"] == declared
    res = second.get("/packages/demo-pkg/" + V1.name + ".metadata")
    assert res.status_code == 200
    assert res.content == expected
    monkeypatch.undo()


def test_extraction_failure_omits_declaration_but_wheel_still_served(tmp_path, monkeypatch):
    client = TestClient(create_app(data_dir=tmp_path))
    store = client.app.state.store
    indexer = client.app.state.metadata_indexer

    def boom(*args, **kwargs):
        raise OSError("simulated read failure")

    monkeypatch.setattr("app.store.PackageStore.write_metadata_bytes", boom)
    assert upload(client, V1).status_code == 201

    html = client.get("/simple/demo-pkg/").text
    assert "data-core-metadata" not in html
    assert "demo_pkg-1.0.0-py3-none-any.whl" in html
    item = simple_json(client)["files"][0]
    assert "core-metadata" not in item
    assert client.get("/packages/demo-pkg/" + V1.name + ".metadata").status_code == 404

    # The distribution itself is still downloadable and intact.
    res = client.get("/packages/demo-pkg/" + V1.name)
    assert res.status_code == 200
    assert res.content == V1.read_bytes()

    # Once the fault clears, the sweep (also the reindex API) fills it in.
    monkeypatch.undo()
    summary = indexer.sweep()
    assert summary["extracted"] == 1
    assert simple_json(client)["files"][0]["core-metadata"]["sha256"] == sha256(
        wheel_metadata_bytes(V1)
    )
    res = client.get("/packages/demo-pkg/" + V1.name + ".metadata")
    assert res.status_code == 200
    assert res.content == wheel_metadata_bytes(V1)


def test_legacy_volume_without_metadata_is_backfilled(tmp_path):
    """Simulate a data volume written before PEP 658 support: no sidecars."""
    import json

    client = TestClient(create_app(data_dir=tmp_path))
    assert upload(client, V1).status_code == 201
    state = json.loads((tmp_path / "state.json").read_text())
    files = state["projects"]["demo-pkg"]["versions"]["1.0.0"]["files"]
    for entry in files.values():
        entry.pop("metadata", None)
    (tmp_path / "state.json").write_text(json.dumps(state))
    for sidecar in (tmp_path / "metadata").rglob("*.metadata"):
        sidecar.unlink()

    second = TestClient(create_app(data_dir=tmp_path))
    assert "core-metadata" not in simple_json(second)["files"][0]
    # Old volume still serves the wheel.
    assert second.get("/packages/demo-pkg/" + V1.name).status_code == 200

    second.app.state.metadata_indexer.sweep()
    item = simple_json(second)["files"][0]
    assert item["core-metadata"]["sha256"] == sha256(wheel_metadata_bytes(V1))
    assert second.get(item["url"] + ".metadata").status_code == 200
    # No re-upload was needed; the wheel bytes are unchanged.
    assert second.get(item["url"]).content == V1.read_bytes()


def test_metadata_reindex_endpoint_requires_token_when_configured(tmp_path):
    client = TestClient(create_app(data_dir=tmp_path, token="s3cret"))
    data = V1.read_bytes()
    assert client.post(
        "/api/upload",
        headers={"X-API-Token": "s3cret"},
        data={"project": "demo-pkg", "version": "1.0.0", "sha256": sha256(data)},
        files={"file": (V1.name, data, "application/octet-stream")},
    ).status_code == 201
    assert client.post("/api/metadata/reindex").status_code == 403
    res = client.post("/api/metadata/reindex", headers={"X-API-Token": "s3cret"})
    assert res.status_code == 200
    assert res.json()["extracted"] == 0  # upload already extracted it


def test_metadata_404_for_unknown_file(client):
    assert client.get("/packages/demo-pkg/nope.whl.metadata").status_code == 404
    assert client.get("/packages/nope-pkg/" + V1.name + ".metadata").status_code == 404


def test_metadata_served_for_every_version_not_just_first(client):
    """Regression: multiple versions share a project; lookup must scan all of them."""
    assert upload(client, V1).status_code == 201
    assert upload(client, V2).status_code == 201
    for wheel in (V1, V2):
        res = client.get("/packages/demo-pkg/" + wheel.name + ".metadata")
        assert res.status_code == 200, wheel.name
        assert res.content == wheel_metadata_bytes(wheel)
    for item in simple_json(client)["files"]:
        name = item["filename"]
        wheel = V1 if "1.0.0" in name else V2
        assert item["core-metadata"]["sha256"] == sha256(wheel_metadata_bytes(wheel))


def test_missing_sidecar_file_is_withdrawn_then_rebuilt(tmp_path):
    client = TestClient(create_app(data_dir=tmp_path))
    assert upload(client, V1).status_code == 201
    sidecar = client.app.state.store.metadata_path("demo-pkg", V1.name)
    sidecar.unlink()

    # Index must not advertise a link that 404s, and the .metadata URL 404s.
    assert "core-metadata" not in simple_json(client)["files"][0]
    assert client.get("/packages/demo-pkg/" + V1.name + ".metadata").status_code == 404

    client.app.state.metadata_indexer.sweep()
    assert simple_json(client)["files"][0]["core-metadata"]["sha256"] == sha256(
        wheel_metadata_bytes(V1)
    )


def test_identical_reupload_heals_missing_metadata(tmp_path, monkeypatch):
    client = TestClient(create_app(data_dir=tmp_path))
    monkeypatch.setattr(
        "app.store.PackageStore.write_metadata_bytes",
        lambda *a, **k: (_ for _ in ()).throw(OSError("fault")),
    )
    assert upload(client, V1).status_code == 201
    assert "core-metadata" not in simple_json(client)["files"][0]

    monkeypatch.undo()
    again = upload(client, V1)  # byte-identical, same filename
    assert again.status_code == 200
    assert again.json()["created"] is False
    assert again.json()["metadata_sha256"] == sha256(wheel_metadata_bytes(V1))
    assert simple_json(client)["files"][0]["core-metadata"]["sha256"] == sha256(
        wheel_metadata_bytes(V1)
    )
