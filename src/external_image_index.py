"""Exact image-content lookup for the three external reference libraries."""
from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from PIL import Image

from src import storage
from src.db import is_mysql, json_extract, on_conflict_update
from src.schema import EXTERNAL_SOURCE_CATEGORIES
from src.tag.images import MAX_SOURCE_BYTES

_MIGRATION = "external_image_digest_v1"
_move_fill_lock = Lock()


def file_digest(path: Path) -> str:
    with path.open("rb") as source:
        first = source.read(1024 * 1024)
        if not first:
            raise ValueError("图片为空")
        hashed = hashlib.sha256(first)
        for block in iter(lambda: source.read(1024 * 1024), b""):
            hashed.update(block)
    return hashed.hexdigest()


def _storage_mode(path: Path) -> tuple[bool, bool]:
    """Whether the importer preserves the byte stream, and whether conversion drops frames."""
    with Image.open(path) as image:
        try:
            orientation = image.getexif().get(274, 1) or 1
        except (OSError, ValueError, SyntaxError):
            orientation = None
        preserved = image.format in {"JPEG", "PNG", "WEBP", "GIF", "BMP"} and orientation == 1
        flattened = not preserved and getattr(image, "n_frames", 1) > 1
    return preserved, flattened


def upload_digest(path: Path, *, extracted: Path | None = None) -> str:
    """Flattened multi-frame uploads must be identified by their whole original file."""
    preserved, flattened = _storage_mode(path)
    if flattened:
        return file_digest(path)
    if preserved:
        return file_digest(extracted if extracted is not None else path)
    if extracted is not None:
        return file_digest(extracted)
    from src.extract.office import extract_from_image
    with TemporaryDirectory() as folder:
        record, = extract_from_image(path, Path(folder))
        return file_digest(Path(record.image_path))


def _source_marker(path: Path) -> str:
    # The extractor embeds the first 8 hex digits of the original file's MD5 in its archive name.
    # This marker establishes provenance only; duplicate matching always uses the full SHA-256.
    with path.open("rb") as source:
        checksum = hashlib.md5(usedforsecurity=False)
        for block in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()[:8]


def archived_digest(archive: Path, ref: str, source: dict) -> str:
    """Recover the upload identity if this PNG may have been converted from a multi-frame image."""
    if source.get("source_type") not in {"image", "upload"} or archive.suffix.lower() != ".png":
        return file_digest(archive)
    ref_name = Path(ref).name
    marker = Path(ref_name).stem.rpartition("_")[2]
    has_marker = len(marker) == 8 and all(c in "0123456789abcdef" for c in marker)
    raw_name = Path(source.get("source_file") or "").name
    if raw_name.lower().endswith(".png") and (
        (has_marker and _source_marker(archive) == marker) or (not has_marker and raw_name == ref_name)
    ):
        return file_digest(archive)
    from src import catalog
    source_ref = source.get("source_path") or (str(catalog.RAW_DIR / raw_name) if raw_name else None)
    if source_ref and not storage.is_remote(source_ref):
        raw = Path(source_ref).resolve()
        if raw.is_relative_to(catalog.RAW_DIR.resolve()) and raw.is_file():
            if has_marker and _source_marker(raw) != marker:
                raise ValueError("原始文件与归档来源不一致")
            # Legacy paths without a marker can use an exact byte identity. An ambiguous
            # conversion remains pending rather than treating a first frame as its original.
            if not has_marker:
                archive_hash = file_digest(archive)
                if file_digest(raw) != archive_hash:
                    raise ValueError("缺少可核对的归档来源标记")
                return archive_hash
            return upload_digest(raw, extracted=archive)
    raise ValueError("缺少能够确认归档帧数的上传原件")


def _pending_select(conn):
    dialect = "mysql" if is_mysql(conn) else "sqlite"
    fields = ("source_type", "source_file", "source_path")
    source = ", ".join(f"{json_extract('r.payload', '$.source.' + field, dialect=dialect)} AS {field}"
                       for field in fields)
    return (f"SELECT d.record_id, d.image_path, {source} FROM external_image_digests d "
            "JOIN records r ON d.record_id=r.id AND d.image_path=r.image_path WHERE d.sha256 IS NULL ")


def seed_history(conn) -> None:
    """Register old records as pending without opening images during service startup."""
    if conn.execute("SELECT 1 FROM migrations WHERE name=?", (_MIGRATION,)).fetchone():
        return
    dialect = "mysql" if is_mysql(conn) else "sqlite"
    category = json_extract("r.payload", "$.source_category", dialect=dialect)
    conn.execute(
        "INSERT INTO external_image_digests (record_id, image_path) SELECT r.id, r.image_path FROM records r "
        f"WHERE r.review_status <> 'rejected' AND {category} IN (?,?,?) "
        "AND NOT EXISTS (SELECT 1 FROM external_image_digests d WHERE d.record_id=r.id)", EXTERNAL_SOURCE_CATEGORIES)
    conn.execute("INSERT INTO migrations (name) VALUES (?)", (_MIGRATION,))


def sync_record(conn, record, before: dict, local_ref: str, digest: str | None = None) -> bool:
    """Synchronize membership; return whether this write left a new pending image."""
    was_external = before.get("source_category") in EXTERNAL_SOURCE_CATEGORIES and before.get("review_status") != "rejected"
    if record.source_category not in EXTERNAL_SOURCE_CATEGORIES or record.review_status == "rejected":
        if was_external:
            conn.execute("DELETE FROM external_image_digests WHERE record_id=?", (record.id,))
        return False
    if was_external and before.get("image_path") == record.image_path and digest is None:
        return False
    if digest is None and local_ref and not storage.is_remote(local_ref):
        try:
            digest = archived_digest(Path(local_ref), record.image_path, record.source.model_dump())
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            pass  # NULL is pending and retryable; it never matches a file.
    dialect = "mysql" if is_mysql(conn) else "sqlite"
    conn.execute("INSERT INTO external_image_digests (record_id, image_path, sha256) VALUES (?,?,?) "
                 + on_conflict_update("record_id", ["image_path", "sha256"], dialect=dialect),
                 (record.id, record.image_path, digest))
    return digest is None


def find_matches(conn, digests) -> dict[str, dict[str, dict]]:
    """Return one live representative per hash and source, including legacy duplicate groups."""
    distinct = sorted(set(digests))
    result = {}
    dialect = "mysql" if is_mysql(conn) else "sqlite"
    category = json_extract("r.payload", "$.source_category", dialect=dialect)
    name = json_extract("r.payload", "$.source.source_file", dialect=dialect)
    for start in range(0, len(distinct), 400):
        chunk = distinct[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT d.sha256, r.id, {category} AS category, {name} AS name FROM external_image_digests d "
            "JOIN records r ON r.id=d.record_id AND r.image_path=d.image_path "
            f"WHERE d.sha256 IN ({marks}) AND r.review_status <> 'rejected' AND {category} IN (?,?,?) "
            "ORDER BY r.id", (*chunk, *EXTERNAL_SOURCE_CATEGORIES),
        ):
            hits = result.setdefault(row["sha256"], {})
            hits.setdefault(row["category"], {"id": row["id"], "category": row["category"], "name": row["name"]})
    return result


def match_state(digests, matches):
    """Snapshot only the record links that can affect the user's import decision."""
    return {digest: {category: match["id"] for category, match in matches.get(digest, {}).items()}
            for digest in digests}


def lock_digests(conn, digests):
    # Acquire before the transaction's first consistent read. SQLite already holds BEGIN IMMEDIATE.
    # Ordered stripes avoid gap-locking unrelated, not-yet-existing digests on InnoDB.
    if is_mysql(conn):
        buckets = sorted({d[:2] for d in digests})
        conn.executemany("INSERT INTO external_image_lock_buckets (bucket) VALUES (?) "
                         "ON DUPLICATE KEY UPDATE bucket=VALUES(bucket)", [(b,) for b in buckets])


def blocking_original(hits, category: str, keep_cross: bool):
    if category in hits:
        return hits[category]
    return None if keep_cross else next(iter(hits.values()), None)


def pending_count(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM external_image_digests WHERE sha256 IS NULL").fetchone()[0])


def _index_rows(rows):
    """Hash outside a transaction, then recheck pending paths under the write lock."""
    from src import catalog

    updates, failures = [], []
    for row in rows:
        rid, ref = row["record_id"], row["image_path"]
        try:
            with storage.temporary_original(ref, max_bytes=MAX_SOURCE_BYTES) as path:
                with Image.open(path) as image:
                    image.verify()
                updates.append((archived_digest(path, ref, dict(row)), rid, ref))
        except Exception:
            failures.append(rid)
    if not updates:
        return 0, failures
    with catalog._database(bump_catalog=False) as conn:
        marks = ",".join("?" for _ in updates)
        lock = " FOR UPDATE" if is_mysql(conn) else ""
        pending_refs = {(r[0], r[1]) for r in conn.execute(
            f"SELECT record_id, image_path FROM external_image_digests WHERE record_id IN ({marks}) "
            f"AND sha256 IS NULL{lock}", [rid for _, rid, _ in updates])}
        current = [args for args in updates if (args[1], args[2]) in pending_refs]
        if current:
            conn.executemany("UPDATE external_image_digests SET sha256=? WHERE record_id=? AND image_path=?", current)
    return len(current), failures


def fill_moved_records(ids):
    """Only fetch missing originals for this source move, after the HTTP response."""
    from src import catalog

    with _move_fill_lock:
        for start in range(0, len(ids), 100):
            chunk = ids[start:start + 100]
            marks = ",".join("?" for _ in chunk)
            with catalog.read_database() as conn:
                rows = list(conn.execute(_pending_select(conn) + f"AND d.record_id IN ({marks})", chunk))
            _index_rows(rows)


def backfill(*, limit: int | None = None, after: str = "") -> dict:
    """Resume pending originals in bounded pages; historical duplicates remain intact."""
    from src import catalog

    cursor = after
    scanned = indexed = failed = 0
    failed_samples = []
    while limit is None or scanned < limit:
        size = min(100, limit - scanned) if limit is not None else 100
        with catalog.read_database() as conn:
            rows = list(conn.execute(_pending_select(conn) + "AND d.record_id > ? ORDER BY d.record_id LIMIT ?",
                                     (cursor, size)))
        if not rows:
            break
        cursor = rows[-1]["record_id"]
        scanned += len(rows)
        completed, failures = _index_rows(rows)
        indexed += completed
        failed += len(failures)
        failed_samples.extend(failures[:10 - len(failed_samples)])
    with catalog.read_database() as conn:
        pending = pending_count(conn)
    return {"scanned": scanned, "indexed": indexed, "failed": failed, "pending": pending,
            "failed_samples": failed_samples, "last_record_id": cursor}
