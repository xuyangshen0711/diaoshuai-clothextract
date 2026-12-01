"""Persistent completeness and staged, optimistic, idempotent table imports."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from src import catalog, storage
from src.factory.archive import archive_db_fields, parse_archive_rows, write_archive
from src.factory.origins import factory_origin, purchased_styles
from src.factory.codes import parse_style_code
from src.factory.excel_io import (cell_at, column_index, find_header, load_sheet_rows, parse_number,
                                 plain_text, sheet_headers, table_kind_from_headers)
from src.factory import season_sources
from src.factory.sales import (
    _stored_totals, _write_lines, _write_summary, classify_line, is_total_row, parse_sales_rows, write_stock_lines,
)
from src.factory.sales_policy import historical_range, policy_summary
from src.factory.sales_deletion import KEYS as SALES_KEYS, _json, capture_batch, mutation_lock, public_report, read_rows, row_id
from src.factory.tables import gap_report, now, own_factory_images
from src.factory.import_impact import import_impact, projected_impact


def completeness(
    conn,
    *,
    verify_remote: bool = True,
    archives: set[str] | None = None,
    sales: set[str] | None = None,
    extra_codes: set[str] | None = None,
) -> list[dict]:
    if archives is None:
        archives = {r[0] for r in conn.execute("SELECT DISTINCT style_code FROM style_variants")}
    if sales is None:
        sales = {r[0] for table in ("style_sales", "style_order_lines")
                 for r in conn.execute(f"SELECT DISTINCT style_code FROM {table}")}
    images = own_factory_images(conn)
    if verify_remote:
        available = storage.existing_files(record.image_path for record in images.values())
    else:
        available = {
            record.image_path
            for record in images.values()
            if record.image_path and (storage.is_remote(record.image_path) or Path(record.image_path).is_file())
        }
    result = []
    for code in sorted(archives | sales | set(images) | (extra_codes or set())):
        record = images.get(code)
        has_image = bool(record and record.image_path in available)
        missing = []
        if not has_image:
            missing.append("image")
        if code not in archives:
            missing.append("archive")
        result.append({"style_code": code, "has_image": has_image, "has_archive": code in archives,
                       "has_sales": code in sales, "record_id": record.id if has_image else None,
                       "pending_review": bool(has_image and record.review_status == "pending"), "missing": missing})
    return result


def _other_workspace_codes(conn):
    return {row[0] for row in conn.execute(
        "SELECT style_code FROM style_stock_lines UNION SELECT style_code FROM style_production "
        "UNION SELECT style_code FROM style_design_guide") if row[0]}


def workspace(status="missing", query="", page=1, page_size=20, *, verify_remote: bool = True) -> dict:
    if not verify_remote:
        from src.factory.library import load_index

        idx = load_index()
        purchased = idx.purchased
        archives = set(idx.variants)
        sales = set(idx.sales) | set(idx.orders)
        others = set()
        if status == "all":
            with catalog.read_database() as conn:
                others = _other_workspace_codes(conn)
        images: dict = {}
        for rec in catalog.load_catalog():
            if rec.source_category == "本厂产品" and rec.style_code and rec.review_status != "rejected":
                images[rec.style_code] = rec
        available = {
            rec.image_path
            for rec in images.values()
            if rec.image_path and (storage.is_remote(rec.image_path) or Path(rec.image_path).is_file())
        }
        items = []
        for code in sorted(archives | sales | set(images) | others):
            rec = images.get(code)
            has_image = bool(rec and rec.image_path in available)
            missing = []
            if not has_image:
                missing.append("image")
            if code not in archives:
                missing.append("archive")
            items.append({
                "style_code": code,
                "has_image": has_image,
                "has_archive": code in archives,
                "has_sales": code in sales,
                "record_id": rec.id if has_image else None,
                "pending_review": bool(has_image and rec.review_status == "pending"),
                "missing": missing,
            })
        policy = {"reference_rows": 0, "reference_quantity": 0, "note": ""}
    else:
        with catalog.read_database() as conn:
            purchased = purchased_styles(conn)
            others = _other_workspace_codes(conn) if status == "all" else None
            items = completeness(conn, verify_remote=True, extra_codes=others)
            policy = policy_summary(conn)
    counts = {"styles": len(items), "missing_images": sum(not r["has_image"] for r in items),
              "missing_archives": sum(not r["has_archive"] for r in items),
              "no_sales": sum(not r["has_sales"] for r in items),
              "pending_review": sum(r["pending_review"] for r in items)}
    filtered = [r for r in items if query.upper().strip() in r["style_code"].upper() and (
        status == "all" or (status == "missing" and r["missing"]) or
        (status == "image" and not r["has_image"]) or
        (status == "archive" and not r["has_archive"]) or (status == "no_sales" and not r["has_sales"]))]
    offset = (page - 1) * page_size
    rows = filtered[offset:offset + page_size]
    for row in rows:
        row["factory_origin"] = factory_origin(row["style_code"], purchased)
    return {"counts": counts, "items": rows, "total": len(filtered),
            "page": page, "page_size": page_size, "sales_policy": policy}


def _fingerprint(conn, complete=None, *, tables_data: dict[str, list[dict]] | None = None) -> str:
    state: dict = {"style_grouping": "starred_style_codes_v1", "archive_template": "product_table_provided_columns_v2"}
    for table in ("style_variants", "style_sales", "style_order_lines"):
        raw_rows = (
            tables_data[table]
            if tables_data is not None and table in tables_data
            else [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]
        )
        decorated = [(json.dumps(r, sort_keys=True, default=str), r) for r in raw_rows]
        decorated.sort(key=lambda pair: pair[0])
        state[table] = [pair[1] for pair in decorated]
    state["images"] = [(r["style_code"], r["has_image"], r["record_id"])
                       for r in (completeness(conn) if complete is None else complete)]
    return hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()


def _row_data(kind, item):
    if kind == "archive":
        return archive_db_fields(item)
    return {k: v for k, v in item.items() if k != "extra_json"}


def _plan(conn, kind, rows, fmt, *, table_rows: list[dict] | None = None):
    table = "style_variants" if kind == "archive" else "style_order_lines" if fmt == "sales_lines" else "style_sales"
    keys = ["variant_code"] if kind == "archive" else (
        ["order_no", "variant_code", "color", "size_label"] if fmt == "sales_lines" else
        ["variant_code", "color", "size_label", "year", "period"])
    if table_rows is not None:
        existing = {tuple(r[k] for k in keys): r for r in table_rows}
    else:
        variants = sorted({r["variant_code"] for r in rows if r.get("variant_code")})
        existing = {}
        for i in range(0, len(variants), 500):
            chunk = variants[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            for r in conn.execute(f"SELECT * FROM {table} WHERE variant_code IN ({placeholders})", chunk):
                existing[tuple(r[k] for k in keys)] = dict(r)
    planned = []
    for item in rows:
        previous = existing.get(tuple(item[k] for k in keys))
        data = _row_data(kind, item)
        equal = previous is not None and all(previous.get(k) == v for k, v in data.items())
        planned.append({"row": item, "action": "unchanged" if equal else "updated" if previous else "new"})
    return planned


def _issues(path, kind, fmt, *, sheet_rows=None) -> tuple[list, int]:
    rows = load_sheet_rows(path) if sheet_rows is None else sheet_rows
    header, headers = find_header(rows, "大货款号" if kind == "archive" else "款号")
    idx = {name: column_index(headers, name) for name in headers if name}
    issues = []
    ignored = 0
    for number, row in enumerate(rows[header + 1:], header + 2):
        text = " ".join(str(c or "") for c in row)
        code = parse_style_code(cell_at(row, idx.get("大货款号" if kind == "archive" else "款号")))
        if not text.strip() or (code is None and (is_total_row(row, idx) if kind == "sales" else any(w in text for w in ("合计", "总计")))):
            ignored += 1
            continue
        message = ""
        if code is None:
            message = "款号为空或格式无效"
        elif kind == "sales":
            if fmt == "sales_lines" and classify_line(row, idx) != "order":
                continue  # 备单、1 件小备单、无金额发样：按规则不计销量，不算异常
            missing = [name for name in ("颜色", "尺码") if not plain_text(cell_at(row, idx.get(name)))]
            missing += [name for name in ("订单数量", "订单金额") if parse_number(cell_at(row, idx.get(name))) is None]
            if fmt == "sales_lines" and not plain_text(cell_at(row, idx.get("订单号", idx.get("订单")))):
                missing.append("订单号")
            if missing:
                message = "缺少或无法识别：" + "、".join(missing)
        if message:
            issues.append({"row": number, "style_code": code.raw if code else plain_text(cell_at(row, idx.get("款号", idx.get("大货款号")))), "message": message})
    return issues, ignored


def _folder() -> Path:
    path = catalog.PROCESSED_DIR / "table-previews"
    path.mkdir(parents=True, exist_ok=True)
    return path


def preview_table(path: Path, filename: str, requested_kind: str) -> dict:
    sheet_rows = load_sheet_rows(path)
    kind = table_kind_from_headers(sheet_headers(sheet_rows))
    if kind in season_sources.TABLES:
        return _preview_season_source(path, filename, requested_kind, kind, sheet_rows)
    if kind not in {"archive", "sales"}:
        raise ValueError("未识别到商品资料表、订单数据、生产数据或款式指示书，请检查表头。")
    stock_lines: list[dict] = []
    if kind == "archive":
        rows, skipped, warnings, recognized = parse_archive_rows(path, sheet_rows=sheet_rows)
        meta = {**recognized, "skipped_rows": skipped, "warnings": warnings}
    else:
        rows, meta = parse_sales_rows(path, sheet_rows=sheet_rows)
        stock_lines = meta.pop("stock_lines", [])
    issues, ignored = _issues(path, kind, meta["format"], sheet_rows=sheet_rows)
    del sheet_rows
    token = uuid4().hex
    season_replace = None
    with catalog.read_database() as conn:
        tables_data = {
            t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")]
            for t in ("style_variants", "style_sales", "style_order_lines")
        }
        target_table = (
            "style_variants" if kind == "archive"
            else "style_order_lines" if meta["format"] == "sales_lines"
            else "style_sales"
        )
        if kind == "archive":
            existing = {r["variant_code"]: r for r in tables_data[target_table]}
            effective = [{**existing.get(r["variant_code"], {}), **r} for r in rows]
            missing_fields = [r["variant_code"] for r in effective if not r.get("category") or not r.get("material")]
            if missing_fields:
                meta["warnings"] = [*warnings, f"{len(missing_fields)} 款缺少一级品类或原料名称（"
                                    + "、".join(missing_fields[:8]) + ("等" if len(missing_fields) > 8 else "")
                                    + "），季度款式分析会单列为「未填品类 / 其他原料」，建议补填后重新导入。"]
        plan = _plan(conn, kind, rows, meta["format"], table_rows=tables_data[target_table])
        archive_codes = {r["style_code"] for r in tables_data["style_variants"]}
        sales_codes = {r["style_code"] for r in tables_data["style_sales"]} | {
            r["style_code"] for r in tables_data["style_order_lines"]
        }
        complete = completeness(conn, archives=archive_codes, sales=sales_codes)
        state = _fingerprint(conn, complete, tables_data=tables_data)
        codes = sorted({r["style_code"] for r in rows})
        selected = set(codes)
        gaps = [r for r in complete if r["style_code"] in selected]
        ordered = {r["variant_code"] for r in tables_data["style_order_lines"]}
        summarized = {r["variant_code"] for r in tables_data["style_sales"]}
        if kind == "sales":
            before_sales = {
                row_id("orders", r): {"kind": "orders", "row": r}
                for r in tables_data["style_order_lines"]
            }
            before_sales.update(
                (row_id("summary", r), {"kind": "summary", "row": r})
                for r in tables_data["style_sales"]
            )
            impact = projected_impact(
                before_sales, plan, "orders" if meta["format"] == "sales_lines" else "summary", rows,
            )
            if meta["format"] == "sales_lines":
                season_replace = _season_replace_preview(conn, before_sales, plan, rows, stock_lines)
        else:
            impact = None
    collisions = sorted({r["variant_code"] for r in rows} & (summarized if meta["format"] == "sales_lines" else ordered)) if kind == "sales" else []
    response = {"token": token, "kind": kind, "requested_kind": requested_kind, "source_file": filename,
                "format": meta["format"], "format_label": meta["format_label"], "meta": meta,
                "row_count": len(rows), "style_codes": codes,
                "counts": {action: sum(p["action"] == action for p in plan) for action in ("new", "updated", "unchanged")},
                "issues": issues, "issue_count": len(issues), "ignored_rows": ignored,
                "samples": [{**p["row"], "action": p["action"]} for p in plan[:8]],
                "overlap_variants": collisions,
                "missing_images": sorted(set(codes) - {r["style_code"] for r in gaps if r["has_image"]}),
                "can_confirm": bool(rows)}
    if impact is not None:
        response["impact"] = impact
    if kind == "sales" and meta["format"] == "sales_lines":
        response["season_replace"] = season_replace
        response["exclusions"] = {name: meta.get(name, 0) for name in (
            "sample_rows", "sample_quantity", "stock_rows", "stock_quantity", "tiny_stock_rows", "tiny_stock_quantity")}
        response["exclusions"]["stock_style_count"] = len({r["variant_code"] for r in stock_lines})
    manifest = {"response": response, "rows": rows, "base_rows": rows, "fingerprint": state, "created_at": now(),
                "stock_lines": stock_lines}
    (_folder() / f"{token}.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return response


def confirm_table(token: str, acknowledge=False, historical_start="", historical_end="", replace_season=False) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("预览编号无效，请重新选择文件。")
    with mutation_lock, catalog._database() as conn:
        previous = conn.execute("SELECT payload FROM factory_import_history WHERE id=?", (token,)).fetchone()
        if previous:
            return public_report(json.loads(previous[0]))
        path = _folder() / f"{token}.json"
        if not path.is_file():
            raise ValueError("预览已失效，请重新选择文件。")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        age = datetime.now(timezone.utc) - datetime.fromisoformat(manifest["created_at"])
        if age.total_seconds() > 86400:
            raise ValueError("预览已超过 24 小时，请重新选择文件。")
        preview = manifest["response"]
        if preview["kind"] in season_sources.TABLES:
            report = _confirm_season_source(conn, token, manifest, acknowledge)
            return public_report(report)
        if manifest["fingerprint"] != _fingerprint(conn):
            raise catalog.CatalogConflict("资料在预览后有更新，请重新预览再导入。")
        if "historical_start" in preview and (preview["historical_start"], preview["historical_end"]) != (historical_start, historical_end):
            raise ValueError("日期范围与预览不一致，请重新预览范围。")
        if not preview["can_confirm"]:
            raise ValueError("没有可导入的有效行，请修正表格后重试。")
        if (preview["issue_count"] or preview["meta"].get("reconciled") is False) and not acknowledge:
            raise ValueError("请先核对异常行或合计差异，再确认只导入有效行。")
        rows = manifest["rows"]
        fmt, kind = preview["format"], preview["kind"]
        if historical_start or historical_end:
            if kind != "sales" or fmt == "sales_lines":
                raise ValueError("仅销量汇总可作为历史补充。")
            rows = _historical_rows(conn, rows, historical_start, historical_end)
        plan = _plan(conn, kind, rows, fmt)
        changed = [p["row"] for p in plan if p["action"] != "unchanged"]
        before_sales = read_rows(conn) if kind == "sales" else {}
        row_kind = "orders" if fmt == "sales_lines" else "summary"
        stock_lines = manifest.get("stock_lines", [])
        removed: dict = {}
        seasons: list[str] = []
        if replace_season:
            info = preview.get("season_replace") or {}
            if kind != "sales" or fmt != "sales_lines" or not info.get("available"):
                raise ValueError("只有带年度、季节列的订单明细可以整季替换。")
            seasons, removed = _season_removals(before_sales, rows, stock_lines)
            if seasons != info["seasons"] or len(removed) != info["removed_rows"]:
                raise catalog.CatalogConflict("订单数据在预览后有变化，请重新预览再导入。")
        if kind == "sales":
            expected_impact = projected_impact(before_sales, plan, row_kind, rows, historical_start, historical_end,
                                               removed=removed.keys())
            # Old API callers could supply a historical range at confirmation. Keep that
            # route compatible; the UI still requires re-previewing every range change.
            same_range = (preview.get("historical_start", ""), preview.get("historical_end", "")) == (historical_start, historical_end)
            shown = preview["season_replace"]["impact"] if replace_season else preview.get("impact")
            if shown is not None and same_range and shown != expected_impact:
                raise catalog.CatalogConflict("导入影响已变化，请重新预览后再确认。")
        replaced = _delete_replaced(conn, token, preview, seasons, removed) if removed else None
        writer = write_archive if kind == "archive" else _write_lines if fmt == "sales_lines" else _write_summary
        imported, updated = writer(conn, changed, preview["source_file"])
        if kind == "sales" and fmt == "sales_lines":
            write_stock_lines(conn, stock_lines, preview["source_file"], replace_seasons=seasons or None)
        if historical_start:
            extra = json.dumps({"historical": {"start": historical_start, "end": historical_end}})
            for r in rows:
                conn.execute("UPDATE style_sales SET extra_json=? WHERE variant_code=? AND color=? AND size_label=? AND `year`=? AND period=?",
                             (extra, r["variant_code"], r["color"], r["size_label"], r["year"], r["period"]))
        quantity, amount = _stored_totals(conn, preview["style_codes"])
        report = {**preview["meta"], "id": token, "kind": kind, "source_file": preview["source_file"],
                  "created_at": now(), "imported": imported, "updated": updated,
                  "unchanged": len(rows) - len(changed), "row_count": len(rows),
                  "style_codes": preview["style_codes"], "issue_count": preview["issue_count"],
                  "stored_quantity": quantity, "stored_amount": round(amount, 2), **gap_report(conn),
                  "sales_policy": policy_summary(conn)}
        if kind == "sales" and fmt == "sales_lines":
            report["exclusions"] = preview.get("exclusions", {})
            report["season_replace"] = {"enabled": bool(replace_season), "seasons": seasons,
                                        "removed_rows": len(removed), **(replaced or {})}
        if kind == "sales":
            after_sales = read_rows(conn)
            actual_impact = import_impact(before_sales, after_sales, row_kind, rows)
            if actual_impact != expected_impact:
                raise catalog.CatalogConflict("实际匹配结果与预览不一致，本次导入已撤销。请核对订单号、款号、颜色和尺码后重新预览。")
            report["impact"] = actual_impact
            report["_sales_rows"] = capture_batch(before_sales, after_sales, row_kind, rows)
            report["_sales_references"] = sorted(row_id(row_kind, row) for row in rows)
        conn.execute("INSERT INTO factory_import_history (id, payload, created_at) VALUES (?, ?, ?)",
                     (token, json.dumps(report, ensure_ascii=False), report["created_at"]))
    from src.factory.library import invalidate_factory_snapshot

    invalidate_factory_snapshot()
    return public_report(report)


def history() -> list[dict]:
    with catalog.read_database() as conn:
        return [public_report(json.loads(r[0])) for r in conn.execute("SELECT payload FROM factory_import_history ORDER BY created_at DESC LIMIT 30")]


def _historical_rows(conn, rows, historical_start, historical_end):
    try:
        start, end = date.fromisoformat(historical_start), date.fromisoformat(historical_end)
        if start > end:
            raise ValueError()
    except ValueError:
        raise ValueError("请填写有效的历史起止日期，开始日期不能晚于结束日期。")
    variants = {r["variant_code"] for r in rows}
    for order in conn.execute("SELECT variant_code, order_date FROM style_order_lines"):
        if order["variant_code"] in variants and (not order["order_date"] or historical_start <= order["order_date"][:10] <= historical_end):
            raise ValueError("历史范围与已有订单重叠，或订单缺少日期。请缩小范围或仅保留汇总用于核对。")
    for sale in conn.execute("SELECT * FROM style_sales"):
        scope = historical_range(sale)
        if sale["variant_code"] in variants and scope and scope != (historical_start, historical_end) and scope[0] <= historical_end and historical_start <= scope[1]:
            raise ValueError("历史范围与已导入的历史补充重叠，请核对后重试。")
    rows = [{**r, "year": str(start.year), "period": f"{historical_start}:{historical_end}"} for r in rows]
    return rows


def replan_table(token: str, historical_start="", historical_end="") -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("预览编号无效，请重新选择文件。")
    path = _folder() / f"{token}.json"
    if not path.is_file():
        raise ValueError("请重新选择文件。")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    preview = manifest["response"]
    if preview["kind"] != "sales" or preview["format"] == "sales_lines":
        raise ValueError("仅销量汇总可调整历史范围。")
    with catalog.read_database() as conn:
        if manifest["fingerprint"] != _fingerprint(conn):
            raise catalog.CatalogConflict("资料在预览后有更新，请重新选择文件。")
        rows = manifest.get("base_rows", manifest["rows"])
        if historical_start or historical_end:
            rows = _historical_rows(conn, rows, historical_start, historical_end)
        plan = _plan(conn, "sales", rows, preview["format"])
        impact = projected_impact(read_rows(conn), plan, "summary", rows, historical_start, historical_end)
    new_token = uuid4().hex
    preview.update(token=new_token, historical_start=historical_start, historical_end=historical_end,
                   counts={action: sum(p["action"] == action for p in plan) for action in ("new", "updated", "unchanged")},
                   samples=[{**p["row"], "action": p["action"]} for p in plan[:8]], impact=impact)
    manifest["rows"] = rows
    (_folder() / f"{new_token}.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return preview


# ---------------------------------------------------------------- 整季替换（订单明细）
def _season_removals(before_sales, rows, stock_lines) -> tuple[list[str], dict]:
    """同季节、但新表里已经没有的旧订单明细（ERP 里已删除或改单）。"""
    seasons = sorted({r.get("season", "") for r in rows if r.get("season")}
                     | {s["season"] for s in stock_lines if s.get("season")})
    incoming = {row_id("orders", r) for r in rows}
    removed = {key: entry for key, entry in before_sales.items()
               if entry["kind"] == "orders" and entry["row"].get("season") in seasons and key not in incoming}
    return seasons, removed


def _season_replace_preview(conn, before_sales, plan, rows, stock_lines) -> dict:
    seasons, removed = _season_removals(before_sales, rows, stock_lines)
    stock_removed = 0
    if seasons:
        incoming = {(s["order_no"], s["variant_code"], s["color"], s["size_label"]) for s in stock_lines}
        marks = ", ".join("?" for _ in seasons)
        stock_removed = sum(
            (r["order_no"], r["variant_code"], r["color"], r["size_label"]) not in incoming
            for r in conn.execute("SELECT order_no, variant_code, color, size_label FROM style_stock_lines "
                                  f"WHERE season IN ({marks})", seasons))
    old = sorted((entry["row"] for entry in removed.values()),
                 key=lambda r: (r.get("order_date", ""), r.get("order_no", ""), r.get("variant_code", "")))
    return {
        "available": bool(seasons), "default": bool(seasons), "seasons": seasons,
        "blank_season_rows": sum(1 for r in rows if not r.get("season")),
        "removed_rows": len(removed),
        "removed_quantity": sum(int(r["quantity"]) for r in old),
        "removed_amount": round(sum(float(r["amount"]) for r in old), 2),
        "removed_style_count": len({r["style_code"] for r in old}),
        "removed_samples": [{k: r.get(k, "") for k in ("order_no", "variant_code", "color", "size_label",
                                                       "quantity", "order_date")} for r in old[:10]],
        "stock_removed_rows": stock_removed,
        "impact": projected_impact(before_sales, plan, "orders", rows, removed=removed.keys()),
    }


def _delete_replaced(conn, token, preview, seasons, removed) -> dict:
    """整季替换移除的旧明细先完整备份到「销量删除记录」，可以在「管理订单数据」里恢复。"""
    audit_id = uuid4().hex
    created = now()
    rows = [removed[key]["row"] for key in sorted(removed)]
    quantity = sum(int(r["quantity"]) for r in rows)
    amount = round(sum(float(r["amount"]) for r in rows), 2)
    audit = {"id": audit_id, "created_at": created, "scope": "season_replace", "batch_id": token,
             "preview": {"row_count": len(rows), "order_rows": len(rows), "summary_rows": 0,
                         "style_codes": sorted({r["style_code"] for r in rows}),
                         "batch": {"name": f"整季替换移除的旧明细：{preview['source_file']}（{'、'.join(seasons)}）",
                                   "protected": 0, "legacy": False},
                         "removed_quantity": quantity, "removed_amount": amount},
             "rows": {key: removed[key] for key in sorted(removed)}}
    conn.execute("INSERT INTO sales_deletions (id, payload, created_at) VALUES (?, ?, ?)", (audit_id, _json(audit), created))
    fields = SALES_KEYS["orders"]
    names = ", ".join(f"`{f}`" for f in fields)
    one = "(" + ", ".join("?" for _ in fields) + ")"
    for offset in range(0, len(rows), 100):
        chunk = rows[offset:offset + 100]
        conn.execute(f"DELETE FROM style_order_lines WHERE ({names}) IN (" + ", ".join(one for _ in chunk) + ")",
                     tuple(r[f] for r in chunk for f in fields))
    return {"backup_id": audit_id, "removed_quantity": quantity, "removed_amount": amount}


# ---------------------------------------------------------------- 生产数据 / 款式指示书
def _season_fingerprint(conn, kind) -> str:
    state = {"rows": sorted(json.dumps(r, sort_keys=True, default=str) for r in season_sources.read_table(conn, kind))}
    if kind == "production":
        state["archive"] = sorted(f"{r['variant_code']}\0{r['season']}"
                                  for r in conn.execute("SELECT variant_code, season FROM style_variants"))
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _preview_season_source(path, filename, requested_kind, kind, sheet_rows) -> dict:
    rows, meta, issues, ignored = season_sources.parse(kind, path, sheet_rows=sheet_rows)
    token = uuid4().hex
    with catalog.read_database() as conn:
        planned = season_sources.plan(conn, kind, rows)
        scope = season_sources.replace_scope(conn, kind, rows)
        state = _season_fingerprint(conn, kind)
        archive_codes = {r[0] for r in conn.execute("SELECT variant_code FROM style_variants")}
    warnings, notes = [], []
    if kind == "production":
        if meta.get("has_both_quantity_columns"):
            warnings.append("表格同时包含「下单数」和「计划」两列，本次仅按「下单数」列导入，已忽略「计划」列。")
        if scope["unknown_codes"]:
            codes = scope["unknown_codes"]
            warnings.append(f"{len(codes)} 个款号不在商品资料里（{'、'.join(codes[:8])}{'等' if len(codes) > 8 else ''}），"
                            "无法判断季节；仍会导入，季度分析会提示。")
        if meta["blank_plan_rows"]:
            qty_label = meta.get("quantity_column") or "下单数"
            warnings.append(f"{meta['blank_plan_rows']} 行没有填{qty_label}，按 0 件导入；这些款仍算「已生产」。")
        notes.append("生产数据按季节整体覆盖：同季节旧的生产数据以本表为准，本表没有的旧行会移除。")
    else:
        outside = len({r["variant_code"] for r in rows} - archive_codes)
        notes.append(f"共 {meta['source_rows']} 行版次，合并为 {len(rows)} 个设计款；其中 {outside} 款尚未进入商品资料（未下展厅）。")
        notes.append("款式指示书按表内季节整体覆盖：同季节旧数据以本表为准。")
    meta.update(warnings=warnings, notes=notes)
    if kind == "production":
        removed = sorted(
            scope["removed"],
            key=lambda r: (r.get("variant_code", ""), r.get("color", ""), r.get("size_label", "")),
        )
        removed_fields = ("variant_code", "color", "size_label", "quantity", "design_code", "source_file")
    else:
        removed = sorted(
            scope["removed"],
            key=lambda r: (r.get("season", ""), r.get("variant_code", "")),
        )
        removed_fields = ("variant_code", "season", "design_code", "designer", "craftsman", "material", "source_file")
    response = {
        "token": token, "kind": kind, "requested_kind": requested_kind, "source_file": filename,
        "format": meta["format"], "format_label": meta["format_label"], "meta": meta,
        "row_count": len(rows), "style_codes": sorted({r["style_code"] for r in rows}),
        "counts": {action: sum(p["action"] == action for p in planned) for action in ("new", "updated", "unchanged")},
        "issues": issues, "issue_count": len(issues), "ignored_rows": ignored,
        "samples": [{**p["row"], "action": p["action"]} for p in planned[:8]],
        "overlap_variants": [], "missing_images": [], "can_confirm": bool(rows),
        "season_replace": {"available": True, "default": True, "mandatory": True, "seasons": scope["seasons"],
                           "removed_rows": len(removed),
                           "removed_samples": [{k: r.get(k, "") for k in removed_fields} for r in removed]},
    }
    manifest = {"response": response, "rows": rows, "base_rows": rows, "fingerprint": state, "created_at": now()}
    (_folder() / f"{token}.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return response


def _confirm_season_source(conn, token, manifest, acknowledge) -> dict:
    preview = manifest["response"]
    kind = preview["kind"]
    if manifest["fingerprint"] != _season_fingerprint(conn, kind):
        raise catalog.CatalogConflict("资料在预览后有更新，请重新预览再导入。")
    if not preview["can_confirm"]:
        raise ValueError("没有可导入的有效行，请修正表格后重试。")
    if preview["issue_count"] and not acknowledge:
        raise ValueError("请先核对异常行，再确认只导入有效行。")
    rows = manifest["rows"]
    scope = season_sources.replace_scope(conn, kind, rows)
    imported, updated, removed = season_sources.write(conn, kind, rows, scope["removed"], preview["source_file"])
    report = {**preview["meta"], "id": token, "kind": kind, "source_file": preview["source_file"], "created_at": now(),
              "imported": imported, "updated": updated, "unchanged": len(rows) - imported - updated,
              "row_count": len(rows), "style_codes": preview["style_codes"], "issue_count": preview["issue_count"],
              "season_replace": {"enabled": True, "seasons": scope["seasons"], "removed_rows": removed},
              "archive_without_image": [], "image_without_archive": [], "sales_without_image": []}
    conn.execute("INSERT INTO factory_import_history (id, payload, created_at) VALUES (?, ?, ?)",
                 (token, json.dumps(report, ensure_ascii=False), report["created_at"]))
    return report
