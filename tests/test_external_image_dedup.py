"""Exact external-image checks in staged, legacy, concurrent and historical imports."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from api import main as api
from src import catalog, external_image_index as index, import_jobs, storage
from test_own_factory import _jpeg
from test_response_speed import CountingOSSBucket, _make_approved_record
from test_review_workflow import store  # noqa: F401


def stage(client, category, files):
    plan = client.post("/api/import/uploads", json={"category": category, "files": [
        {"name": name, "size": len(raw)} for name, raw in files]})
    assert plan.status_code == 201, plan.text
    base = "/api/import/uploads/" + plan.json()["id"]
    for i, (name, raw) in enumerate(files):
        assert client.put(f"{base}/files/{i}?offset=0", files={"file": (name, raw)}).status_code == 200
    return base, client.post(base + "/inspect").json()


def submit(client, base, indices, keep=(), backend="mock"):
    result = client.post(base + "/commit", json={"indices": indices, "backend": backend, "keep_cross_source_indices": keep})
    assert result.status_code == 202, result.text
    return client.get("/api/import/jobs/" + result.json()["id"]).json()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(import_jobs, "submit_job", import_jobs.run_job)
    return TestClient(api.app)


@pytest.fixture
def tag_calls(monkeypatch):
    get_tagger = import_jobs.get_tagger
    calls = []
    class CountingTagger:
        name = "mock"
        def tag(self, path, notes):
            calls.append(path)
            return get_tagger("mock").tag(path, notes)
    monkeypatch.setattr(import_jobs, "get_tagger", lambda _: CountingTagger())
    return calls


def test_external_same_batch_same_source_and_cross_source(client, tag_calls):
    red, blue = _jpeg("red"), _jpeg("blue")
    base, preview = stage(client, "网图趋势", [("a.jpg", red), ("资料/改名.jpg", red), ("b.jpg", blue)])
    assert [r["action"] for r in preview["items"]] == ["new", "duplicate", "new"]
    assert "a.jpg" in preview["items"][1]["message"]
    assert preview["unindexed_external_images"] == 0
    # A client may ignore inspection. The server still skips before tagging.
    job = submit(client, base, [0, 1, 2])
    assert (job["succeeded"], job["skipped"], len(tag_calls)) == (2, 1, 2)
    assert job["duplicate_examples"][0]["file"] == "改名.jpg"
    base2, second = stage(client, "网图趋势", [("entirely-new-name.jpg", red)])
    row, = second["items"]
    assert row["action"] == "duplicate"
    original, = row["originals"]
    assert (original["name"], original["category"]) == ("a.jpg", "网图趋势")
    assert client.get("/api/records/" + original["id"]).status_code == 200
    assert submit(client, base2, [0], keep=[0])["skipped"] == 1
    cross, preview = stage(client, "品牌资料包", [("look.jpg", red)])
    assert preview["items"][0]["action"] == "cross_source" and preview["items"][0]["originals"] == [original]
    assert submit(client, cross, [0], backend="deferred")["status"] == "completed"
    assert len(tag_calls) == 2
    opted, _ = stage(client, "品牌资料包", [("another.jpg", blue), ("look.jpg", red)])
    rejected = client.post(opted + "/commit", json={"indices": [1], "backend": "mock", "keep_cross_source_indices": [0]})
    assert rejected.status_code == 422
    assert submit(client, opted, [1], keep=[1])["succeeded"] == 1
    assert submit(client, opted, [1], keep=[1])["succeeded"] == 1 and len(tag_calls) == 3
    _, repeated = stage(client, "品牌资料包", [("again.jpg", red)])
    assert repeated["items"][0]["action"] == "duplicate"
    assert {h["category"] for h in repeated["items"][0]["originals"]} == {"品牌资料包", "网图趋势"}
    assert len(catalog.load_library_catalog()) == 3


def test_sealed_batch_discards_only_unsubmitted_duplicate_staging_files(client):
    raw = _jpeg("gold")
    original, _ = stage(client, "网图趋势", [("one.jpg", raw)])
    submit(client, original, [0])
    mixed, preview = stage(client, "网图趋势", [("dupe.jpg", raw), ("new.jpg", _jpeg("maroon"))])
    job = submit(client, mixed, [1])
    assert job["succeeded"] == 1
    folder = catalog.RAW_DIR / "batches" / job["id"] / "files"
    assert not (folder / "0.jpg").exists()
    assert (folder / "1.jpg").is_file()
    assert client.post(mixed + "/inspect").json() == preview
    assert submit(client, mixed, [1])["id"] == job["id"]
    assert len(catalog.load_catalog()) == 2


def test_stale_inspection_keeps_upload_available_for_recheck(client):
    raw = _jpeg("purple")
    first, _ = stage(client, "网图趋势", [("first.jpg", raw)])
    waiting, _ = stage(client, "品牌资料包", [("new-name.jpg", raw)])
    submit(client, first, [0])
    payload = {"indices": [0], "backend": "mock"}
    stale = client.post(waiting + "/commit", json=payload)
    assert stale.status_code == 409 and "重新检查" in stale.json()["detail"]
    check = client.post(waiting + "/inspect").json()["items"][0]
    assert check["action"] == "cross_source"
    assert client.post("/api/records/bulk-delete", json={"ids": [check["originals"][0]["id"]]}).status_code == 200
    assert client.post(waiting + "/commit", json=payload).status_code == 409
    assert client.post(waiting + "/inspect").json()["items"][0]["action"] == "new"
    assert submit(client, waiting, [0])["succeeded"] == 1


def test_legacy_direct_upload_checks_cross_source_opt_in(client, tag_calls):
    raw = _jpeg("gold")
    def post(category, *, keep=False):
        parts = [("files", ("legacy.jpg", raw, "image/jpeg")), ("source_categories", (None, category))]
        if keep:
            parts.append(("keep_cross_source_indices", (None, "0")))
        response = client.post("/api/import/jobs?backend=mock", files=parts)
        if response.status_code != 202:
            return response.status_code, None
        return 202, client.get("/api/import/jobs/" + response.json()["id"]).json()
    assert post("网图趋势")[1]["succeeded"] == 1
    assert post("市调拍照")[1]["skipped"] == 1
    assert post("市调拍照", keep=True)[1]["succeeded"] == 1
    assert post("市调拍照", keep=True)[1]["skipped"] == 1
    assert post("本厂产品", keep=True)[0] == 422
    assert len(tag_calls) == len(catalog.load_catalog()) == 2


def test_external_distinct_images_and_factory_sources_do_not_block(client, store):
    red = _jpeg("red")
    own, _ = stage(client, "本厂产品", [("516083.jpg", red)])
    assert submit(client, own, [0])["succeeded"] == 1
    assert client.patch("/api/import/factory-origin", json={"style_codes": ["516083"], "origin": "外采"}).status_code == 200
    recompressed = BytesIO()
    with Image.open(BytesIO(red)) as picture:
        picture.save(recompressed, format="JPEG", quality=55)
    inputs = [("red.jpg", red), ("resized.jpg", _jpeg("red", size=(241, 320))),
              ("wine.jpg", _jpeg("maroon")), ("recompressed.jpg", recompressed.getvalue())]
    base, preview = stage(client, "市调拍照", inputs)
    assert [r["action"] for r in preview["items"]] == ["new"] * 4
    assert submit(client, base, [0, 1, 2, 3])["succeeded"] == 4
    assert len(catalog.load_library_catalog()) == 5
    _, factory_repeat = stage(client, "本厂产品", [("516083.jpg", red)])
    assert factory_repeat["items"][0]["action"] == "unchanged"


@pytest.mark.parametrize("fmt, oriented", [("JPEG", True), ("TIFF", False), ("PNG", False), ("GIF", False)])
def test_preview_uses_the_stored_original_representation(fmt, oriented, client):
    # A non-square asymmetric image makes accidental rotations/cropping observable.
    im = Image.new("RGB", (180, 260), "navy")
    im.paste("gold", (0, 0, 45, 70))
    meta = Image.Exif()
    meta[274] = 6
    data = BytesIO()
    im.save(data, format=fmt, **({"exif": meta} if oriented else {}))
    suffix = {"JPEG": "jpg", "TIFF": "tiff", "PNG": "png", "GIF": "gif"}[fmt]
    raw = data.getvalue()
    base, _ = stage(client, "网图趋势", [("source." + suffix, raw)])
    assert submit(client, base, [0])["succeeded"] == 1
    _, preview = stage(client, "网图趋势", [("renamed." + suffix, raw)])
    assert preview["items"][0]["action"] == "duplicate"
    saved, = catalog.load_library_catalog()
    with catalog.read_database() as conn:
        stored = conn.execute("SELECT sha256 FROM external_image_digests WHERE record_id=?", (saved.id,)).fetchone()[0]
    assert stored == sha256(Path(saved.image_path).read_bytes()).hexdigest()


def test_history_backfill_retry_no_oss_reads_during_upload_checks_and_lifecycle(store, client):
    bucket = CountingOSSBucket()
    storage.set_bucket_override(bucket)
    first = _make_approved_record(store, "old1", source_category="网图趋势")
    second = _make_approved_record(store, "old2", source_category="品牌资料包")
    first.source.source_type = "pptx"
    raw = Path(first.image_path).read_bytes()
    assert raw == Path(second.image_path).read_bytes()
    catalog.save_catalog([first, second])
    # Simulate the installed schema upgrading an already populated, duplicate-containing library.
    with catalog._database() as conn:
        conn.execute("DELETE FROM external_image_digests")
        conn.execute("DELETE FROM migrations WHERE name=?", (index._MIGRATION,))
        index.seed_history(conn)
        index.seed_history(conn)
        assert index.pending_count(conn) == 2
    remote = catalog.get_record(second.id).image_path
    key = remote.removeprefix("oss://")
    saved_raw = bucket.objects.pop(key)
    before = index.backfill()
    assert not (catalog.PROCESSED_DIR / "oss-cache").exists()
    assert (before["scanned"], before["indexed"], before["failed"], before["pending"]) == (2, 1, 1, 1)
    base, partial = stage(client, "市调拍照", [("look.jpg", raw)])
    assert partial["unindexed_external_images"] == 1
    bucket.objects[key] = saved_raw
    after = index.backfill()
    assert (after["scanned"], after["indexed"], after["failed"], after["pending"]) == (1, 1, 0, 0)
    bucket.head_calls = bucket.get_calls = bucket.exists_calls = 0
    complete = client.post(base + "/inspect").json()
    assert complete["unindexed_external_images"] == 0
    assert {h["id"] for h in complete["items"][0]["originals"]} == {first.id, second.id}
    assert index.backfill()["scanned"] == 0
    assert (bucket.head_calls, bucket.get_calls, bucket.exists_calls) == (0, 0, 0)
    catalog.assign_source_category([first.id], "市调拍照")
    assert client.post(base + "/inspect").json()["items"][0]["action"] == "duplicate"
    assert client.post("/api/records/bulk-delete", json={"ids": [first.id]}).status_code == 200
    remaining, = client.post(base + "/inspect").json()["items"][0]["originals"]
    assert remaining["id"] == second.id
    catalog.assign_source_category([second.id], "未分类")
    assert client.post(base + "/inspect").json()["items"][0]["action"] == "new"
    response = client.post("/api/records/source-category", json={"ids": [second.id], "source_category": "市调拍照",
                                                                "return_items": False})
    assert response.status_code == 200
    moved = client.post(base + "/inspect").json()
    assert moved["items"][0]["action"] == "duplicate" and moved["unindexed_external_images"] == 0


def test_failed_tag_does_not_claim_image_and_final_gate_rechecks(store, client, monkeypatch):
    raw = _jpeg("teal")
    tagger = import_jobs.get_tagger("mock")
    calls = []
    class FailingOnce:
        name = "mock"
        def tag(self, path, notes):
            calls.append(path)
            if len(calls) == 1:
                raise ValueError("模拟本次识别失败")
            return tagger.tag(path, notes)
    monkeypatch.setattr(import_jobs, "get_tagger", lambda _: FailingOnce())
    base, _ = stage(client, "网图趋势", [("one.jpg", raw), ("two.jpg", raw)])
    partial = submit(client, base, [0, 1])
    assert (partial["status"], partial["failed"], partial["succeeded"]) == ("partial", 1, 1)
    import_jobs.retry_job(partial["id"], "mock")
    import_jobs.run_job(partial["id"])
    assert len(calls) == 2 and len(catalog.load_catalog()) == 1
    assert import_jobs.public_job(import_jobs.get_job(partial["id"]))["skipped"] == 1

    class ConcurrentInsert:
        name = "mock"
        def tag(self, path, notes):
            original = _make_approved_record(store, "other-writer", source_category="网图趋势")
            Path(original.image_path).write_bytes(Path(path).read_bytes())
            catalog.save_catalog([original])
            return tagger.tag(path, notes)
    monkeypatch.setattr(import_jobs, "get_tagger", lambda _: ConcurrentInsert())
    raced, _ = stage(client, "网图趋势", [("race.jpg", _jpeg("pink"))])
    job = submit(client, raced, [0])
    assert job["skipped"] == 1 and job["succeeded"] == 0
    assert job["duplicate_examples"][0]["original"]["name"] == "other-writer.jpg"
    assert len(catalog.load_catalog()) == 2


def test_concurrent_imports_and_legacy_deferred_retry(store, monkeypatch):
    paths = [store / "one.jpg", store / "two.jpg"]
    for path in paths:
        path.write_bytes(_jpeg("navy"))
    inner = import_jobs.get_tagger("mock")
    calls = []
    class SlowTagger:
        name = "mock"
        def tag(self, path, notes):
            calls.append(path)
            time.sleep(.1)
            return inner.tag(path, notes)
    monkeypatch.setattr(import_jobs, "get_tagger", lambda _: SlowTagger())
    deferred = import_jobs.create_import([paths[0]], "deferred", source_categories=["网图趋势"])
    import_jobs.run_job(deferred["id"])
    with catalog._database(bump_catalog=False) as conn:
        old = import_jobs._get(conn, deferred["id"])
        assert old["status"] == "awaiting_ai"
        old["items"][0].pop("image_sha256")
        import_jobs._put(conn, old)
    batches = [import_jobs.create_import([p], "mock", source_categories=["网图趋势"]) for p in paths]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(import_jobs.run_job, [j["id"] for j in batches]))
    import_jobs.retry_job(deferred["id"], "mock")
    import_jobs.run_job(deferred["id"])
    results = [import_jobs.public_job(import_jobs.get_job(j["id"])) for j in [*batches, deferred]]
    assert all(j["status"] == "completed" for j in results)
    assert sum(j["succeeded"] for j in results) == len(calls) == len(catalog.load_catalog()) == 1
    assert sum(j["skipped"] for j in results) == 2


def test_flattened_multiframe_tiff_uses_original_stream_for_preview_worker_and_history(store, client):
    def tiff(second):
        out = BytesIO()
        Image.new("RGB", (96, 128), "red").save(
            out, format="TIFF", save_all=True, append_images=[Image.new("RGB", (96, 128), second)])
        return out.getvalue()
    blue_tail, green_tail = tiff("blue"), tiff("green")
    base, preview = stage(client, "网图趋势", [("first.tiff", blue_tail), ("different.tiff", green_tail),
                                             ("rename.tiff", blue_tail)])
    assert [r["action"] for r in preview["items"]] == ["new", "new", "duplicate"]
    job = submit(client, base, [0, 1, 2])
    assert (job["succeeded"], job["skipped"]) == (2, 1)
    records = catalog.load_catalog()
    assert len({Path(r.image_path).read_bytes() for r in records}) == 1  # Same visible first frame.
    frame = Path(records[0].image_path).read_bytes()
    with catalog._database() as conn:
        conn.execute("UPDATE external_image_digests SET sha256=NULL")
    assert index.backfill()["indexed"] == 2
    for raw in (blue_tail, green_tail):
        _, report = stage(client, "网图趋势", [("copy.tiff", raw), ("first-frame.png", frame)])
        assert [r["action"] for r in report["items"]] == ["duplicate", "new"]
    original = Path(records[0].source.source_path)
    original.unlink()
    with catalog._database() as conn:
        conn.execute("UPDATE external_image_digests SET sha256=NULL WHERE record_id=?", (records[0].id,))
    result = index.backfill()
    assert result["failed"] == result["pending"] == 1
    _, report = stage(client, "网图趋势", [("only-the-first-frame.png", frame)])
    assert report["items"][0]["action"] == "new" and report["unindexed_external_images"] == 1


def test_backfill_uses_bounded_temporary_download_and_preserves_warm_and_stale_cache(store, monkeypatch):
    from types import SimpleNamespace
    bucket = CountingOSSBucket()
    storage.set_bucket_override(bucket)
    raw = _jpeg("navy")
    key, ref = "test/old.jpg", "oss://test/old.jpg"
    bucket.objects[key] = raw
    downloads = []
    original_get = bucket.get_object
    def get(key, **kwargs):
        downloads.append(key)
        return original_get(key, **kwargs)
    monkeypatch.setattr(bucket, "get_object", get)
    cache = catalog.PROCESSED_DIR / "oss-cache" / key
    with storage.temporary_original(ref, max_bytes=len(raw)) as cold:
        assert cold.read_bytes() == raw
        assert not cache.exists()
    assert not cold.exists() and downloads == [key]
    warm = storage.local_file(ref)
    with storage.temporary_original(ref, max_bytes=len(raw)) as reuse:
        assert reuse == warm
    assert warm.is_file() and downloads == [key]
    stamp = warm.with_name(warm.name + ".etag")
    stamp.write_text("old-version")
    with storage.temporary_original(ref, max_bytes=len(raw)) as fresh:
        assert fresh != warm and fresh.read_bytes() == raw
    assert not fresh.exists() and warm.read_bytes() == raw and stamp.read_text() == "old-version"
    with pytest.raises(ValueError):
        with storage.temporary_original(ref, max_bytes=len(raw) - 1):
            pass
    monkeypatch.setattr(bucket, "head_object", lambda _: SimpleNamespace(content_length=16, etag="mismatch"))
    with pytest.raises(OSError):
        with storage.temporary_original(ref, max_bytes=len(raw)):
            pass
    assert warm.read_bytes() == raw and stamp.read_text() == "old-version"
