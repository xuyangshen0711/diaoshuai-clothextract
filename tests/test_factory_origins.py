"""Factory sourcing across uploads, gallery management and product reports."""
from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api import main as api
from src import catalog, import_jobs
from src.analytics_season import SeasonFilters, build_season_report, render_season_workbook
from src.analytics_yarn import YarnReportFilters, build_yarn_preview, render_yarn_workbook
from src.factory.origins import purchased_styles
from test_analytics_yarn_table import _insert_order
from test_own_factory import _jpeg
from test_review_workflow import store  # noqa: F401
from test_season_analysis import _full_dataset, load_archive


def stage(client, pictures, category="本厂产品"):
    response = client.post("/api/import/uploads", json={"category": category, "files": [
        {"name": code + ".jpg", "style_code": code, "size": len(raw)} for code, raw in pictures
    ]})
    assert response.status_code == 201, response.text
    base = "/api/import/uploads/" + response.json()["id"]
    for i, (_, raw) in enumerate(pictures):
        response = client.put(f"{base}/files/{i}?offset=0", files={"file": ("part", raw)})
        assert response.status_code == 200
    return base, client.post(base + "/inspect").json()["items"]


def assign(client, codes, origin):
    return client.patch("/api/import/factory-origin", json={"style_codes": codes, "origin": origin})


def test_mixed_upload_inherits_source_on_replacement_and_batch_edits_are_atomic(store, monkeypatch):
    monkeypatch.setattr(import_jobs, "submit_job", import_jobs.run_job)
    client = TestClient(api.app)
    base, rows = stage(client, [("516083", _jpeg("red")), ("516083*6", _jpeg("blue"))])
    assert [r["factory_origin"] for r in rows] == ["本厂", "本厂"]
    plan = {"indices": [0, 1], "backend": "mock", "factory_origins": {"1": "外采"}}
    assert client.post(base + "/commit", json={**plan, "factory_origins": {"2": "外采"}}).status_code == 422
    assert client.post(base + "/commit", json=plan).status_code == 202

    def gallery(origin):
        return client.get("/api/catalog", params={"source_category": "本厂产品", "factory_origin": origin}).json()["items"]

    own, = gallery("本厂")
    bought, = gallery("外采")
    assert (own["style_code"], bought["style_code"], bought["source_category"]) == ("516083", "516083*6", "本厂产品")
    assert client.get("/api/records/" + bought["id"]).json()["factory_origin"] == "外采"
    replacement, rows = stage(client, [("516083*6", _jpeg("green"))])
    assert (rows[0]["action"], rows[0]["factory_origin"]) == ("replacement", "外采")
    assert client.post(replacement + "/commit", json={"indices": [0], "backend": "mock"}).status_code == 202
    assert gallery("外采")[0]["id"] == bought["id"]

    assert assign(client, ["516083", "999999"], "外采").status_code == 409
    assert gallery("本厂")[0]["style_code"] == "516083"
    assert assign(client, ["516083", "516083*6"], "待确认").status_code == 422
    assert assign(client, ["516083", "516083*6"], "外采").json()["count"] == 2
    assert not gallery("本厂")
    assert assign(client, ["516083*6"], "本厂").status_code == 200
    # A replay of a completed upload cannot reverse a later manual edit.
    assert client.post(base + "/commit", json=plan).status_code == 202
    assert {r["style_code"] for r in gallery("本厂")} == {"516083*6"}
    external, _ = stage(client, [("887766", _jpeg("navy"))], "网图趋势")
    assert client.post(external + "/commit", json={
        "indices": [0], "backend": "mock", "factory_origins": {"0": "外采"}
    }).status_code == 422
    assert client.get("/api/catalog?factory_origin=未知").status_code == 422


def test_direct_upload_and_tracking_for_an_order_only_style(store, monkeypatch):
    monkeypatch.setattr(import_jobs, "submit_job", import_jobs.run_job)
    client = TestClient(api.app)
    fields = [("files", ("sample.jpg", _jpeg("green"), "image/jpeg")),
              ("source_categories", (None, "本厂产品")), ("style_codes", (None, "516083")),
              ("factory_origins", (None, "外采"))]
    assert client.post("/api/import/jobs?backend=mock", files=fields).status_code == 202
    rows = client.get("/api/catalog?factory_origin=外采").json()["items"]
    assert [r["style_code"] for r in rows] == ["516083"]

    with catalog._database() as conn:
        _insert_order(conn, order_no="orphan", variant_code="778801", style_code="778801",
                      color="红", quantity=27, amount=2700, customer_raw="甲",
                      order_date="2026-10-06", season="2026秋")
    assert assign(client, ["778801"], "外采").status_code == 200
    filters = SeasonFilters(seasons=["2026秋"])
    with catalog.read_database() as conn:
        result = build_season_report(conn, filters, full=True)
    assert result["overview"]["sku"] == 0 and result["overview"]["quantity"] == 0
    assert result["tracking_overview"]["quantity"] == result["detail"]["orders_table"][0]["quantity"] == 27
    assert result["tracking_overview"]["amount"] == 2700
    cycle_row, = result["detail"]["cycle"]["rows"]
    assert (cycle_row["code"], cycle_row["kind"], cycle_row["total"]) == ("778801", "订单", 27)
    assert "778801" not in str(result["checks"])
    assert "778801" in str(result["tracking_checks"])
    # Reclassifying a gallery-only style unrelated to this season keeps the export usable.
    assert assign(client, ["516083"], "本厂").status_code == 200
    with catalog.read_database() as conn:
        assert build_season_report(conn, filters)["snapshot"] == result["snapshot"]


def test_sources_for_styles_without_photos_persist_and_split_all_report_sheets(store):
    _full_dataset(store)
    client = TestClient(api.app)
    params = {"status": "all", "verify_remote": "false"}
    all_rows = client.get("/api/import/workspace", params=params).json()["items"]
    missing_photo = next(r for r in all_rows if r["style_code"] == "663169")
    assert missing_photo["factory_origin"] == "本厂" and not missing_photo["has_image"]
    assert any(r["style_code"] == "663999" for r in all_rows)  # guide-only style
    season = SeasonFilters(seasons=["2026秋", "2026冬"], include_brand=True)
    yarn_filter = YarnReportFilters(seasons=season.seasons, time_mode="date",
                                    start_date="2026-01-01", end_date="2026-12-31")

    def read():
        with catalog.read_database() as conn:
            report = build_season_report(conn, season, full=True)
            yarn = build_yarn_preview(conn, yarn_filter, acknowledge_missing=True)["report"]
            assert build_season_report(conn, season)["snapshot"] == report["snapshot"]
        return report, yarn

    before, original_yarn = read()
    assert assign(client, ["663169", "663999"], "外采").status_code == 200
    load_archive(store)
    with catalog.read_database() as conn:
        assert purchased_styles(conn) == {"663169", "663999"}
    mixed, yarn = read()
    assert mixed["snapshot"] != before["snapshot"]
    assert yarn == original_yarn and yarn["materials_totals"]["quantity"] == 8870
    yarn_book = load_workbook(BytesIO(render_yarn_workbook(yarn)))
    assert any(8870 in row for row in yarn_book["纱线汇总"].values)
    assert mixed["overview"]["sku"] == before["overview"]["sku"] - 2
    assert mixed["overview"]["quantity"] == 50 and mixed["overview"]["produced"] == 0
    assert mixed["tracking_overview"] == before["overview"]
    assert mixed["detail"]["orders_table"] == before["detail"]["orders_table"]
    assert mixed["detail"]["cycle"] == before["detail"]["cycle"]
    assert mixed["detail"]["stock"] == before["detail"]["stock"]
    assert "663169" not in str(mixed["walls"]) and "沈爱和" not in str(mixed["people"])
    assert sum(row["quantity"] for row in mixed["materials"]["rows"]) == 50
    assert sum(row["quantity"] for row in mixed["categories"]["rows"]) == 50
    assert "深焙棕" not in str(mixed["detail"]["colors"])
    assert {r["name"] for r in mixed["people"]["designer"]} == {"曹丹云", "（未填）"}
    for scope in ("tracking", "review", "all"):
        book = load_workbook(BytesIO(render_season_workbook(mixed, {}, export_scope=scope)))
        assert len(book.sheetnames) == {"tracking": 5, "review": 7, "all": 11}[scope]
        if scope != "review":
            for sheet in ("市场款号订补情况", "单款销售周期", "订单与备单的对比", "分款分色订单汇总"):
                assert any("663169" in row for row in book[sheet].values)
        if scope != "tracking":
            for name in ("按品类的款式等级表", "按材质的款式等级表", "按品类的生产销售对比",
                         "按材质的生产销售对比", "按纱线颜色的生产销售", "设计师工艺师动销统计"):
                assert all("663169" not in str(row) and "深焙棕" not in str(row) for row in book[name].values)
    assert assign(client, ["663169", "663999"], "本厂").status_code == 200
    restored, _ = read()
    assert restored["overview"] == before["overview"] and restored["snapshot"] == before["snapshot"]
