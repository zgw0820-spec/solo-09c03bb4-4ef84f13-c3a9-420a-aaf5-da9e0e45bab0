"""Persistent package store for the intranet Simple index.

Layout::

    <data-dir>/
        state.json                 # metadata, atomically replaced on every change
        blobs/<project>/<file>     # immutable, content-addressed by filename+SHA-256
        metadata/<project>/<file>.metadata
                                   # PEP 658 sidecar: raw METADATA bytes from the wheel
        tmp/<uuid>.part            # staged uploads, never indexed

A version-level yank is a tombstone: it is persisted even if the version has no
files yet.  Uploads which finish after the tombstone was created are recorded
as yanked too.  Blobs are never deleted, so previously published links keep
working and re-uploads of the same filename must carry identical content.

The per-file ``metadata`` object is optional and only present once the sidecar
bytes have been written.  ``schema`` stays at 1 so a pre-PEP 658 data volume
loads unchanged; files without ``metadata`` are backfilled by the metadata
indexer.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_YANK_REASON = "yanked"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class FileEntry:
    filename: str
    sha256: str
    size: int
    uploaded_at: str
    # Set only once the PEP 658 sidecar is durable.  Shape:
    # {"sha256": <hex>, "size": <int>, "extracted_at": <isoformat>}
    metadata: Optional[dict] = None

    @property
    def metadata_sha256(self) -> Optional[str]:
        return None if self.metadata is None else self.metadata["sha256"]

    @property
    def metadata_size(self) -> Optional[int]:
        return None if self.metadata is None else int(self.metadata["size"])


@dataclass
class VersionEntry:
    version: str
    yanked: bool = False
    reason: Optional[str] = None
    yanked_at: Optional[str] = None
    files: dict[str, FileEntry] = field(default_factory=dict)


@dataclass
class ProjectEntry:
    normalized: str
    display_name: str
    versions: dict[str, VersionEntry] = field(default_factory=dict)


@dataclass
class CommitResult:
    created: bool
    version_yanked: bool
    version: VersionEntry


class StoreError(Exception):
    status_code = 400


class ConflictError(StoreError):
    status_code = 409


class PackageStore:
    def __init__(self, data_dir: str | Path):
        self.root = Path(data_dir)
        self.blobs_dir = self.root / "blobs"
        self.metadata_dir = self.root / "metadata"
        self.tmp_dir = self.root / "tmp"
        self.state_path = self.root / "state.json"
        self._lock = threading.RLock()
        self._projects: dict[str, ProjectEntry] = {}

        self.root.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.metadata_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._load()

    # ------------------------------------------------------------------ state
    def _load(self) -> None:
        with self._lock:
            if not self.state_path.exists():
                self._projects = {}
                return
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if raw.get("schema") != SCHEMA_VERSION:
                raise RuntimeError(
                    f"unsupported state schema {raw.get('schema')!r} in {self.state_path}"
                )
            projects: dict[str, ProjectEntry] = {}
            for norm, p in raw.get("projects", {}).items():
                versions: dict[str, VersionEntry] = {}
                for ver, v in p.get("versions", {}).items():
                    files = {
                        fn: FileEntry(
                            filename=f["filename"],
                            sha256=f["sha256"],
                            size=int(f["size"]),
                            uploaded_at=f["uploaded_at"],
                            metadata=_load_metadata(f.get("metadata")),
                        )
                        for fn, f in v.get("files", {}).items()
                    }
                    versions[ver] = VersionEntry(
                        version=v["version"],
                        yanked=bool(v.get("yanked", False)),
                        reason=v.get("reason"),
                        yanked_at=v.get("yanked_at"),
                        files=files,
                    )
                projects[norm] = ProjectEntry(
                    normalized=p["normalized"],
                    display_name=p.get("display_name", norm),
                    versions=versions,
                )
            self._projects = projects

    def _serialize_locked(self) -> dict:
        return {
            "schema": SCHEMA_VERSION,
            "projects": {
                norm: {
                    "normalized": p.normalized,
                    "display_name": p.display_name,
                    "versions": {
                        ver: {
                            "version": v.version,
                            "yanked": v.yanked,
                            "reason": v.reason,
                            "yanked_at": v.yanked_at,
                            "files": {
                                fn: {
                                    "filename": f.filename,
                                    "sha256": f.sha256,
                                    "size": f.size,
                                    "uploaded_at": f.uploaded_at,
                                    **(
                                        {"metadata": f.metadata}
                                        if f.metadata is not None
                                        else {}
                                    ),
                                }
                                for fn, f in v.files.items()
                            }
                        }
                        for ver, v in p.versions.items()
                    }
                }
                for norm, p in self._projects.items()
            },
        }

    def _save_locked(self) -> None:
        payload = json.dumps(self._serialize_locked(), indent=2, sort_keys=True)
        fd, tmp_name = _mkstemp_in(self.root, "state.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.state_path)
            _fsync_dir(self.root)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise

    # ----------------------------------------------------------------- helpers
    def new_staging_path(self) -> Path:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        return self.tmp_dir / f"{uuid.uuid4().hex}.part"

    def write_metadata_bytes(self, normalized: str, filename: str, data: bytes) -> str:
        """Durably write the sidecar, atomically.  Returns its SHA-256."""
        path = self.metadata_path(normalized, filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(data).hexdigest()
        fd, tmp_name = _mkstemp_in(path.parent, "meta.")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
            _fsync_dir(path.parent)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
        return digest

    def find_file(self, normalized: str, filename: str) -> Optional[tuple[FileEntry, Path]]:
        with self._lock:
            project = self._projects.get(normalized)
            if project is None:
                return None
            for version in project.versions.values():
                entry = version.files.get(filename)
                if entry is not None:
                    return entry, self.blob_path(normalized, filename)
            return None

    def blob_path(self, normalized: str, filename: str) -> Path:
        return self.blobs_dir / normalized / filename

    def metadata_path(self, normalized: str, filename: str) -> Path:
        """PEP 658 sidecar for the wheel, served at ``<wheel url>.metadata``."""
        return self.metadata_dir / normalized / f"{filename}.metadata"

    def find_metadata(
        self, normalized: str, filename: str
    ) -> Optional[tuple[FileEntry, Path]]:
        """Return the entry plus sidecar path only if metadata is declared *and* present."""
        with self._lock:
            project = self._projects.get(normalized)
            if project is None:
                return None
            for version in project.versions.values():
                entry = version.files.get(filename)
                if entry is None or entry.metadata is None:
                    continue
                path = self.metadata_path(normalized, filename)
                return (entry, path) if path.exists() else None
            return None

    def metadata_candidates(self) -> list[tuple[str, FileEntry]]:
        """Files whose metadata is missing or whose sidecar vanished.

        Returned in stable order so a restart sweep is deterministic.
        """
        with self._lock:
            out: list[tuple[str, FileEntry]] = []
            for norm, project in sorted(self._projects.items()):
                for version in project.versions.values():
                    for filename, entry in sorted(version.files.items()):
                        if entry.metadata is None or not self.metadata_path(
                            norm, filename
                        ).is_file():
                            out.append((norm, entry))
            return out

    def set_metadata(
        self, normalized: str, filename: str, sha256: str, size: int, extracted_at: str
    ) -> Optional[FileEntry]:
        """Record extraction result.  The sidecar bytes must already be durable.

        Returns the updated entry, or None if the file vanished or already had
        metadata recorded (idempotent no-op for a concurrent upload/reindex).
        """
        with self._lock:
            found = self._entry_locked(normalized, filename)
            if found is None:
                return None
            entry = found
            if entry.metadata is not None:
                return entry
            entry.metadata = {
                "sha256": sha256,
                "size": int(size),
                "extracted_at": extracted_at,
            }
            self._save_locked()
            return entry

    def clear_metadata(self, normalized: str, filename: str) -> bool:
        """Withdraw a sidecar declaration (e.g. its file disappeared)."""
        with self._lock:
            entry = self._entry_locked(normalized, filename)
            if entry is None or entry.metadata is None:
                return False
            entry.metadata = None
            self._save_locked()
            return True

    def _entry_locked(self, normalized: str, filename: str) -> Optional[FileEntry]:
        project = self._projects.get(normalized)
        if project is None:
            return None
        for version in project.versions.values():
            entry = version.files.get(filename)
            if entry is not None:
                return entry
        return None

    def _store_sidecar_locked(
        self,
        normalized: str,
        filename: str,
        entry: FileEntry,
        metadata: tuple[bytes, str],
        extracted_at: str,
    ) -> bool:
        """Write + declare a sidecar for an already-published file.  Best effort."""
        try:
            raw, meta_sha = metadata
            written = self.write_metadata_bytes(normalized, filename, raw)
            if written != meta_sha:
                raise ValueError("sidecar digest mismatch")
        except Exception:
            logger.exception(
                "failed to store PEP 658 metadata for %s/%s; "
                "keeping the wheel published without metadata",
                normalized,
                filename,
            )
            return False
        entry.metadata = {
            "sha256": written,
            "size": len(raw),
            "extracted_at": extracted_at,
        }
        return True

    # --------------------------------------------------------------- mutations
    def commit_upload(
        self,
        *,
        normalized: str,
        display_name: str,
        version: str,
        filename: str,
        sha256: str,
        size: int,
        staged_path: Path,
        uploaded_at: str,
        metadata: Optional[tuple[bytes, str]] = None,
    ) -> CommitResult:
        """Publish an already checksum-verified staged file.

        The lock is held across the version-yank check and the metadata save, so
        a yank racing with this upload is always reflected on the resulting file.

        ``metadata`` is ``(raw METADATA bytes, sha256)`` from the wheel.  The
        sidecar is written before the index-state save and is only declared in
        state.json once it is durable, so an interrupted extraction leaves the
        file published without a metadata declaration instead of a broken link.
        """
        with self._lock:
            project = self._projects.get(normalized)
            existing: Optional[FileEntry] = None
            existing_version: Optional[VersionEntry] = None
            if project is not None:
                for v in project.versions.values():
                    if filename in v.files:
                        existing = v.files[filename]
                        existing_version = v
                        break

            if existing is not None:
                if existing.sha256 != sha256:
                    raise ConflictError(
                        "filename already published with different content; "
                        "only a byte-identical re-upload is accepted"
                    )
                if existing_version is not None and existing_version.version != version:
                    raise ConflictError("filename is already attributed to another version")
                blob = self.blob_path(normalized, filename)
                if not blob.exists():
                    # Metadata survived but the blob did not: restore it from the
                    # verified re-upload rather than silently leaving a dead link.
                    blob.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(staged_path, blob)
                else:
                    staged_path.unlink(missing_ok=True)
                if existing.metadata is None and metadata is not None:
                    # A byte-identical re-upload is also a chance to heal a
                    # legacy or previously failed sidecar.
                    if self._store_sidecar_locked(
                        normalized, filename, existing, metadata, uploaded_at
                    ):
                        self._save_locked()
                return CommitResult(
                    created=False,
                    version_yanked=bool(existing_version and existing_version.yanked),
                    version=existing_version,  # type: ignore[arg-type]
                )

            if project is None:
                project = ProjectEntry(normalized=normalized, display_name=display_name)
                self._projects[normalized] = project

            version_entry = project.versions.get(version)
            if version_entry is None:
                version_entry = VersionEntry(version=version)
                project.versions[version] = version_entry

            blob = self.blob_path(normalized, filename)
            blob.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged_path, blob)
            _fsync_dir(blob.parent)

            new_entry = FileEntry(
                filename=filename,
                sha256=sha256,
                size=size,
                uploaded_at=uploaded_at,
            )
            version_entry.files[filename] = new_entry
            if metadata is not None:
                self._store_sidecar_locked(
                    normalized, filename, new_entry, metadata, uploaded_at
                )
            try:
                self._save_locked()
            except BaseException:
                # Keep memory consistent with disk; the orphaned blob and
                # sidecar are harmless and a later upload/sweep reclaims them.
                version_entry.files.pop(filename, None)
                raise

            return CommitResult(
                created=True,
                version_yanked=version_entry.yanked,
                version=version_entry,
            )

    def yank(
        self,
        *,
        normalized: str,
        display_name: str,
        version: str,
        reason: Optional[str],
    ) -> VersionEntry:
        with self._lock:
            project = self._projects.get(normalized)
            if project is None:
                project = ProjectEntry(normalized=normalized, display_name=display_name)
                self._projects[normalized] = project
            entry = project.versions.get(version)
            if entry is None:
                # Tombstone: no files yet, possibly an upload is still in flight.
                entry = VersionEntry(version=version)
                project.versions[version] = entry
            if not entry.yanked:
                entry.yanked = True
                entry.yanked_at = utcnow()
                entry.reason = reason or DEFAULT_YANK_REASON
            elif reason:
                entry.reason = reason
            self._save_locked()
            return entry

    # ------------------------------------------------------------------- reads
    def project_snapshot(self, normalized: str) -> Optional[dict]:
        with self._lock:
            project = self._projects.get(normalized)
            if project is None:
                return None
            return {
                "project": project.normalized,
                "display_name": project.display_name,
                "versions": [
                    {
                        "version": v.version,
                        "yanked": v.yanked,
                        "reason": v.reason,
                        "yanked_at": v.yanked_at,
                        "files": [
                            {
                                "filename": f.filename,
                                "sha256": f.sha256,
                                "size": f.size,
                                "uploaded_at": f.uploaded_at,
                                "metadata": f.metadata,
                            }
                            for f in sorted(v.files.values(), key=lambda f: f.filename)
                        ],
                    }
                    for v in sorted(
                        project.versions.values(), key=lambda v: version_key(v.version)
                    )
                ],
            }

    def public_projects(self) -> list[dict]:
        with self._lock:
            out = []
            for norm, p in sorted(self._projects.items()):
                versions = [
                    v for v in p.versions.values() if v.files
                ]
                if not versions:
                    continue
                out.append(
                    {
                        "project": p.normalized,
                        "display_name": p.display_name,
                        "versions": sorted(
                            [v.version for v in versions], key=version_key
                        ),
                    }
                )
            return out

    def simple_versions(self, normalized: str) -> Optional[list[VersionEntry]]:
        """Snapshot of versions that have files, newest first."""
        with self._lock:
            project = self._projects.get(normalized)
            if project is None:
                return None
            versions = [v for v in project.versions.values() if v.files]
            return sorted(versions, key=lambda v: version_key(v.version), reverse=True)


def _load_metadata(raw: object) -> Optional[dict]:
    """Validate a persisted metadata block; a corrupt one is treated as absent."""
    if not isinstance(raw, dict):
        return None
    sha = raw.get("sha256")
    size = raw.get("size")
    if not isinstance(sha, str) or len(sha) != 64 or not isinstance(size, (int, str)):
        return None
    return {
        "sha256": sha,
        "size": int(size),
        "extracted_at": raw.get("extracted_at"),
    }


def version_key(version: str):
    from packaging.version import InvalidVersion, Version

    try:
        return (1, Version(version))
    except InvalidVersion:
        return (0, version)


def _mkstemp_in(directory: Path, prefix: str) -> tuple[int, str]:
    import tempfile

    fd, name = tempfile.mkstemp(dir=str(directory), prefix=prefix, suffix=".tmp")
    return fd, name


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
