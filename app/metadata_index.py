"""PEP 658 metadata extraction, kept out of the request path.

Published wheels are immutable, so a missing sidecar can be produced from the
already-stored blob at any time.  This lets two situations converge on the same
code path:

* uploads -- extract right after the wheel is verified, before it is indexed;
* legacy volumes -- every file without a ``metadata`` declaration, including
  files whose earlier extraction failed, is retried in the background.

A failed extraction never affects serving: the wheel stays downloadable and the
Simple index simply omits the declaration for that file until it succeeds.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .store import FileEntry, PackageStore

logger = logging.getLogger(__name__)


class MetadataExtractionError(Exception):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def extract_metadata_bytes(wheel_path: Path) -> bytes:
    """Return the raw bytes of the wheel's single ``.dist-info/METADATA``.

    The archive is left untouched on disk; an extraction never rewrites the
    wheel, so the original download URL keeps serving identical bytes.
    """
    with zipfile.ZipFile(wheel_path) as zf:
        candidates = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
        if len(candidates) != 1:
            raise MetadataExtractionError(
                f"wheel must contain exactly one .dist-info/METADATA, found {len(candidates)}"
            )
        return zf.read(candidates[0])


class MetadataIndexer:
    """Extract and persist sidecars; safe to call concurrently from requests.

    All writes go through ``PackageStore``'s own lock, and a file which already
    has metadata is skipped, so a request-path extraction and a background sweep
    cannot disagree about a file.
    """

    def __init__(self, store: PackageStore, extraction_fault: bool = False):
        self.store = store
        self._sweep_lock = threading.Lock()
        # Test/ops hook: simulate an unwritable sidecar directory without
        # fiddling with filesystem permissions.
        self.extraction_fault = extraction_fault

    # ------------------------------------------------------------- one file
    def ensure(self, normalized: str, filename: str, entry: FileEntry) -> Optional[dict]:
        """Make metadata available for one file.  Never raises for I/O issues.

        Returns the declared metadata record, or None while extraction is
        unavailable (the file stays published, just undeclared).
        """
        if entry.metadata is not None:
            path = self.store.metadata_path(normalized, filename)
            if path.exists():
                return entry.metadata
            # State claims a sidecar that is gone (hand-edited volume, lost
            # directory).  Withdraw the declaration before rebuilding it so the
            # index never advertises a dead link.
            self.store.clear_metadata(normalized, filename)
            entry.metadata = None

        blob = self.store.blob_path(normalized, filename)
        if not blob.exists():
            return None
        try:
            if self.extraction_fault:
                raise OSError("simulated sidecar extraction fault")
            raw = extract_metadata_bytes(blob)
            sha = self.store.write_metadata_bytes(normalized, filename, raw)
        except Exception:
            logger.exception(
                "PEP 658 extraction failed for %s/%s; leaving file published "
                "without metadata (will retry on next sweep)",
                normalized,
                filename,
            )
            return None
        sha256 = hashlib.sha256(raw).hexdigest()
        if sha != sha256:
            logger.error("sidecar digest mismatch for %s/%s", normalized, filename)
            return None
        updated = self.store.set_metadata(normalized, filename, sha, len(raw), utcnow())
        if updated is None:
            return None
        # Re-read in case a concurrent request recorded different (identical,
        # because the wheel is immutable) bytes first.
        return updated.metadata

    # --------------------------------------------------------------- sweep
    def sweep(self) -> dict[str, int]:
        """Retry every file whose metadata is missing or whose sidecar vanished."""
        if not self._sweep_lock.acquire(blocking=False):
            return {"skipped": 1, "extracted": 0, "failed": 0}
        extracted = failed = 0
        try:
            for normalized, entry in self.store.metadata_candidates():
                if self.ensure(normalized, entry.filename, entry) is None:
                    failed += 1
                else:
                    extracted += 1
        finally:
            self._sweep_lock.release()
        if extracted or failed:
            logger.info("PEP 658 sweep: extracted=%d failed=%d", extracted, failed)
        return {"skipped": 0, "extracted": extracted, "failed": failed}
