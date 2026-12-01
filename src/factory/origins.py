"""Product sourcing is assigned once per gallery style code, independently of ERP imports."""
from typing import Literal

from src.db import is_mysql, json_extract, on_conflict_update
from src.factory.codes import parse_style_code

FactoryOrigin = Literal["本厂", "外采"]


def purchased_styles(conn) -> frozenset[str]:
    return frozenset(row[0] for row in conn.execute("SELECT style_code FROM factory_purchased_styles"))


def factory_origin(style_code: str, purchased: frozenset[str]) -> FactoryOrigin:
    return "外采" if style_code in purchased else "本厂"


def origin_code(value: str) -> str:
    parsed = parse_style_code(value)
    if not parsed or parsed.suffix or len(parsed.base) > 128:
        raise ValueError("请选择有效的本厂产品关联款号")
    return parsed.base


def set_factory_origins(conn, assignments: dict[str, FactoryOrigin]) -> None:
    # No row means 本厂, including all legacy and ERP-only styles.
    dialect = "mysql" if is_mysql(conn) else "sqlite"
    upsert = on_conflict_update("style_code", ["style_code"], dialect=dialect)
    bought, made = [], []
    for code, origin in sorted(assignments.items()):
        if origin == "外采":
            bought.append((code,))
        elif origin == "本厂":
            made.append(code)
        else:
            raise ValueError("款式来源必须是本厂或外采")
    if bought:
        conn.executemany(f"INSERT INTO factory_purchased_styles (style_code) VALUES (?) {upsert}", bought)
    for start in range(0, len(made), 500):
        batch = made[start:start + 500]
        marks = ",".join("?" for _ in batch)
        conn.execute(f"DELETE FROM factory_purchased_styles WHERE style_code IN ({marks})", batch)


def existing_style_codes(conn, codes: list[str]) -> set[str]:
    dialect = "mysql" if is_mysql(conn) else "sqlite"
    category = json_extract("payload", "$.source_category", dialect=dialect)
    code = json_extract("payload", "$.style_code", dialect=dialect)
    sources = [f"SELECT style_code FROM {table}" for table in (
        "style_variants", "style_sales", "style_order_lines", "style_stock_lines", "style_production", "style_design_guide",
    )]
    sources.append(f"SELECT {code} AS style_code FROM records WHERE {category}='本厂产品' AND review_status <> 'rejected'")
    sql = " UNION ALL ".join(sources)
    result = set()
    for start in range(0, len(codes), 500):
        batch = codes[start:start + 500]
        marks = ",".join("?" for _ in batch)
        result.update(r[0] for r in conn.execute(
            f"SELECT DISTINCT style_code FROM ({sql}) AS known WHERE style_code IN ({marks})", batch))
    return result
