import sqlite3
from datetime import date

import pytest

from irrifarm_scope import (
    IrrifarmScopeError,
    apply_irrifarm_admin_history,
    apply_irrifarm_query_guardrails,
    apply_irrifarm_scope,
)


POLICY = {"motherboards": "MBO_SN", "senshistory": "MBO_SN"}


def _year_branch(year, metric="COUNT(*)"):
    return (
        f"SELECT {year} AS period_year, {metric} AS readings_count FROM senshistory "
        f"WHERE SNS_DtEvent >= '{year}-01-01' AND SNS_DtEvent < '{year + 1}-01-01'"
    )


def test_comparison_routes_three_years_and_keeps_scope_and_empty_period():
    sql = (
        "SELECT period_year, readings_count FROM ("
        + " UNION ALL ".join(_year_branch(year) for year in (2023, 2024, 2025))
        + ") AS comparison ORDER BY period_year"
    )
    today = date(2026, 12, 3)
    guarded, limit = apply_irrifarm_query_guardrails(sql, "mysql", 500, 15000, today=today)
    scoped = apply_irrifarm_scope(guarded, ["SN001"], "mysql", POLICY, archive_years={2023, 2024, 2025}, today=today)
    assert limit == 500
    with sqlite3.connect(":memory:") as connection:
        connection.executescript(
            """
            CREATE TABLE senshistory_2023 (MBO_SN TEXT, SNS_DtEvent TEXT);
            CREATE TABLE senshistory_2024 (MBO_SN TEXT, SNS_DtEvent TEXT);
            CREATE TABLE senshistory_2025 (MBO_SN TEXT, SNS_DtEvent TEXT);
            INSERT INTO senshistory_2023 VALUES ('SN001','2023-01-01'),('SN002','2023-01-01'),('SN001','2024-01-01');
            INSERT INTO senshistory_2024 VALUES ('SN002','2024-03-01');
            INSERT INTO senshistory_2025 VALUES ('SN001','2025-01-01'),('SN001','2025-05-01');
            """
        )
        assert connection.execute(scoped).fetchall() == [(2023, 1), (2024, 0), (2025, 2)]
        admin, _ = apply_irrifarm_admin_history(sql, {2023, 2024, 2025}, 500, 15000, today=today)
        assert connection.execute(admin).fetchall() == [(2023, 2), (2024, 1), (2025, 2)]


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        (" UNION ALL ".join(_year_branch(year) for year in range(2022, 2026)), "at most 3"),
        (_year_branch(2023) + " UNION ALL " + _year_branch(2023), "different calendar year"),
        (_year_branch(2023) + " UNION ALL " + _year_branch(2024, "SNS_DtEvent"), "aggregate metrics only"),
        (_year_branch(2023) + " UNION " + _year_branch(2024), "UNION ALL"),
        (_year_branch(2023) + " UNION ALL " + _year_branch(2024).replace("2024 AS", "2025 AS"), "period_year"),
        (_year_branch(2023) + " UNION ALL " + _year_branch(2024).replace("2025-01-01", "2025-01-02"), "calendar year"),
    ],
)
def test_comparison_rejects_invalid_shapes(sql, message):
    with pytest.raises(IrrifarmScopeError, match=message):
        apply_irrifarm_query_guardrails(sql, "mysql", 500, 15000)


@pytest.mark.parametrize("condition", ["MBO_SN = '<ACCOUNT_NUMBER>'", "MBO_SN IN ('SN001','<controller_serial>')"])
def test_sensor_placeholder_is_not_treated_as_an_empty_period(condition):
    with pytest.raises(IrrifarmScopeError, match="Unresolved MBO_SN placeholder"):
        apply_irrifarm_query_guardrails(_year_branch(2025) + " AND " + condition, "mysql", 500, 15000)


def test_admin_history_routes_all_controllers_and_keeps_query_limits():
    sql = """SELECT COUNT(*) FROM senshistory
        WHERE SNS_DtEvent >= '2025-12-31' AND SNS_DtEvent < '2026-01-02'"""
    routed, limit = apply_irrifarm_admin_history(sql, {2025}, 50, 15000, today=date(2026, 1, 2))
    assert limit == 50
    with sqlite3.connect(":memory:") as connection:
        connection.executescript(
            """
            CREATE TABLE senshistory (MBO_SN TEXT, SNS_DtEvent TEXT);
            CREATE TABLE senshistory_2025 (MBO_SN TEXT, SNS_DtEvent TEXT);
            INSERT INTO senshistory VALUES ('SN001','2025-12-31'), ('SN002','2026-01-01');
            INSERT INTO senshistory_2025 VALUES ('SN001','2025-12-31'), ('SN002','2025-12-31');
            """
        )
        assert connection.execute(routed).fetchone() == (3,)


def test_admin_history_preserves_other_sql_and_explicit_archive_access():
    for sql in (
        "SELECT * FROM proghistory",
        "SELECT COUNT(*) FROM senshistory_2025",
        "WITH senshistory AS (SELECT 1) SELECT * FROM senshistory",
    ):
        assert apply_irrifarm_admin_history(sql, {2025}, 50, 15000) == (sql, None)


def test_admin_history_reports_missing_coverage():
    sql = """SELECT COUNT(*) FROM senshistory
        WHERE SNS_DtEvent >= '2024-12-31' AND SNS_DtEvent < '2025-01-02'"""
    with pytest.raises(IrrifarmScopeError, match="2024"):
        apply_irrifarm_admin_history(sql, {2025}, 50, 15000, today=date(2026, 1, 2))


def test_sensor_archive_routes_a_new_year_range_without_duplicate_or_unscoped_rows():
    sql = """
        WITH readings AS (
            SELECT s.SNS_DtEvent, SUM(s.reading) AS reading_total
            FROM senshistory AS s
            WHERE s.SNS_DtEvent >= '2025-12-31' AND s.SNS_DtEvent < '2026-01-03'
            GROUP BY s.SNS_DtEvent
        )
        SELECT SNS_DtEvent, reading_total FROM readings ORDER BY SNS_DtEvent
    """
    scoped = apply_irrifarm_scope(sql, ["SN001"], "sqlite", POLICY, archive_years={2025}, today=date(2026, 1, 2))
    with sqlite3.connect(":memory:") as connection:
        connection.executescript(
            """
            CREATE TABLE senshistory (MBO_SN TEXT, SNS_DtEvent TEXT, reading INTEGER);
            CREATE TABLE senshistory_2025 (reading INTEGER, SNS_DtEvent TEXT, MBO_SN TEXT);
            INSERT INTO senshistory VALUES
                ('SN001','2025-12-31',1000), ('SN001','2026-01-01',11), ('SN002','2026-01-01',1000);
            INSERT INTO senshistory_2025 VALUES
                (7,'2025-12-31','SN001'), (1000,'2026-01-01','SN001'), (1000,'2025-12-31','SN002');
            """
        )
        assert connection.execute(scoped).fetchall() == [("2025-12-31", 7), ("2026-01-01", 11)]


def test_sensor_archive_missing_year_is_distinct_from_no_readings():
    with pytest.raises(IrrifarmScopeError, match=r"coverage unavailable for year\(s\): 2025"):
        apply_irrifarm_scope(
            "SELECT COUNT(*) FROM senshistory WHERE SNS_DtEvent >= '2025-01-01' AND SNS_DtEvent < '2026-01-01'",
            ["SN001"],
            "mysql",
            POLICY,
            archive_years={2024},
            today=date(2026, 1, 2),
        )


def test_sensor_archive_uses_italian_today_for_relative_ranges():
    sql = """
        SELECT COUNT(*) FROM senshistory
        WHERE SNS_DtEvent >= CURRENT_DATE - INTERVAL 1 DAY AND SNS_DtEvent < CURRENT_DATE + INTERVAL 1 DAY
    """
    sources: set[str] = set()
    scoped = apply_irrifarm_scope(
        sql, ["SN001"], "mysql", POLICY, archive_years={2025}, today=date(2026, 1, 1), telemetry_sources=sources
    )
    assert sources == {"senshistory_2025", "senshistory"}
    assert "senshistory_2025" in scoped
    assert "UNION ALL" in scoped
    assert "CURRENT_DATE" not in scoped
    assert "2026-01-01" in scoped


def test_sensor_archive_cannot_be_queried_directly():
    with pytest.raises(IrrifarmScopeError, match="has no Irrifarm MBO scope rule"):
        apply_irrifarm_scope(
            "SELECT COUNT(*) FROM senshistory_2025",
            ["SN001"],
            "mysql",
            POLICY,
            archive_years={2025},
            today=date(2026, 1, 2),
        )


def test_two_users_and_revoked_scope_do_not_share_warehouse_rows():
    """Exercise rewritten SQL on real rows, not only its rendered text."""
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE motherboards (MBO_SN TEXT, MBO_Alias TEXT)")
        connection.executemany(
            "INSERT INTO motherboards VALUES (?, ?)",
            [("SN001", "Alice"), ("SN002", "Bob"), ("SN003", "Other")],
        )
        sql = "SELECT MBO_SN FROM motherboards ORDER BY MBO_SN"
        for serials, expected in [
            (["SN001"], [("SN001",)]),
            (["SN002"], [("SN002",)]),
            ([], []),
            (["SN001"], [("SN001",)]),
        ]:
            scoped = apply_irrifarm_scope(sql, serials, "sqlite", POLICY)
            assert connection.execute(scoped).fetchall() == expected


def test_join_and_cte_cannot_reintroduce_an_unauthorized_motherboard():
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE motherboards (MBO_SN TEXT)")
        connection.execute("CREATE TABLE senshistory (MBO_SN TEXT, reading INTEGER)")
        connection.executemany("INSERT INTO motherboards VALUES (?)", [("SN001",), ("SN002",)])
        connection.executemany("INSERT INTO senshistory VALUES (?, ?)", [("SN001", 10), ("SN002", 20)])
        scoped = apply_irrifarm_scope(
            """
            WITH readings AS (SELECT MBO_SN, reading FROM senshistory)
            SELECT m.MBO_SN, r.reading
            FROM motherboards m
            JOIN readings r ON r.MBO_SN = m.MBO_SN
            ORDER BY m.MBO_SN
            """,
            ["SN001"],
            "sqlite",
            POLICY,
        )
        assert connection.execute(scoped).fetchall() == [("SN001", 10)]


def test_scopes_a_table_and_preserves_its_alias():
    sql = apply_irrifarm_scope(
        "SELECT m.MBO_SN, m.MBO_Alias FROM motherboards m",
        ["SN002", "SN001"],
        "mysql",
        POLICY,
    )

    assert "FROM (SELECT * FROM motherboards WHERE MBO_SN IN ('SN001', 'SN002')) AS m" in sql


def test_scopes_every_table_in_a_join():
    sql = apply_irrifarm_scope(
        "SELECT s.MBO_SN FROM senshistory s JOIN motherboards m ON m.MBO_SN = s.MBO_SN",
        ["SN001"],
        "mysql",
        POLICY,
    )

    assert sql.count("MBO_SN IN ('SN001')") == 2


def test_empty_access_list_returns_no_rows_from_scoped_sources():
    sql = apply_irrifarm_scope("SELECT * FROM motherboards", [], "mysql", POLICY)

    assert "WHERE FALSE" in sql


def test_rejects_an_unclassified_table():
    with pytest.raises(IrrifarmScopeError, match="no Irrifarm MBO scope rule"):
        apply_irrifarm_scope("SELECT * FROM users", ["SN001"], "mysql", POLICY)


def test_allows_an_explicit_global_table():
    sql = apply_irrifarm_scope("SELECT * FROM products", ["SN001"], "mysql", POLICY, {"products"})

    assert sql == "SELECT * FROM products"


def test_rejects_non_select_statements():
    with pytest.raises(IrrifarmScopeError, match="Only SELECT"):
        apply_irrifarm_scope("DELETE FROM motherboards", ["SN001"], "mysql", POLICY)


def test_query_guardrails_add_limit_and_mysql_timeout():
    guarded, applied_limit = apply_irrifarm_query_guardrails(
        "SELECT MBO_SN FROM motherboards ORDER BY MBO_SN",
        "mysql",
        max_rows=500,
        timeout_ms=30_000,
    )

    assert "MAX_EXECUTION_TIME(30000)" in guarded
    assert guarded.endswith("LIMIT 500")
    assert applied_limit == 500


def test_query_guardrails_clamp_large_limit_and_preserve_small_limit():
    clamped, clamped_limit = apply_irrifarm_query_guardrails(
        "SELECT * FROM motherboards LIMIT 1000", "mysql", 500, 30_000
    )
    preserved, preserved_limit = apply_irrifarm_query_guardrails(
        "SELECT * FROM motherboards LIMIT 20", "mysql", 500, 30_000
    )

    assert clamped.endswith("LIMIT 500")
    assert clamped_limit == 500
    assert preserved.endswith("LIMIT 20")
    assert preserved_limit == 20


def test_query_guardrails_do_not_add_mysql_hint_to_other_dialects():
    guarded, applied_limit = apply_irrifarm_query_guardrails("SELECT * FROM motherboards", "postgresql", 100, 30_000)

    assert "MAX_EXECUTION_TIME" not in guarded
    assert guarded.endswith("LIMIT 100")
    assert applied_limit == 100


def test_query_guardrails_require_bounded_senshistory_period():
    with pytest.raises(IrrifarmScopeError, match="both lower and upper"):
        apply_irrifarm_query_guardrails(
            "SELECT MBO_SN FROM senshistory WHERE SNS_DtEvent >= '2025-01-01'",
            "mysql",
            500,
            30_000,
        )


def test_query_guardrails_reject_senshistory_period_over_366_days():
    with pytest.raises(IrrifarmScopeError, match="more than 366 days"):
        apply_irrifarm_query_guardrails(
            """
            SELECT MBO_SN
            FROM senshistory
            WHERE SNS_DtEvent >= '2024-01-01'
              AND SNS_DtEvent < '2025-01-02'
            """,
            "mysql",
            500,
            30_000,
        )


def test_query_guardrails_allow_bounded_dynamic_senshistory_period():
    guarded, applied_limit = apply_irrifarm_query_guardrails(
        """
        SELECT COUNT(*) AS readings_count
        FROM senshistory
        WHERE SNS_DtEvent >= CURRENT_DATE - INTERVAL 29 DAY
          AND SNS_DtEvent < CURRENT_DATE + INTERVAL 1 DAY
        """,
        "mysql",
        500,
        30_000,
    )

    assert guarded.endswith("LIMIT 500")
    assert applied_limit == 500


def test_query_guardrails_reject_raw_senshistory_period_over_7_days():
    with pytest.raises(IrrifarmScopeError, match="more than 7 days"):
        apply_irrifarm_query_guardrails(
            """
            SELECT MBO_SN, SNS_DtEvent
            FROM senshistory
            WHERE SNS_DtEvent >= '2025-01-01'
              AND SNS_DtEvent < '2025-01-09'
            """,
            "mysql",
            500,
            30_000,
        )


def test_query_guardrails_allow_raw_senshistory_period_of_7_days():
    guarded, applied_limit = apply_irrifarm_query_guardrails(
        """
        SELECT MBO_SN, SNS_DtEvent
        FROM senshistory
        WHERE SNS_DtEvent >= '2025-01-01'
          AND SNS_DtEvent < '2025-01-08'
        """,
        "mysql",
        500,
        30_000,
    )

    assert guarded.endswith("LIMIT 500")
    assert applied_limit == 500


def test_query_guardrails_reject_wide_dynamic_senshistory_period():
    with pytest.raises(IrrifarmScopeError, match="more than 366 days"):
        apply_irrifarm_query_guardrails(
            """
            SELECT COUNT(*) AS readings_count
            FROM senshistory
            WHERE SNS_DtEvent >= CURRENT_DATE - INTERVAL 500 DAY
              AND SNS_DtEvent < CURRENT_DATE + INTERVAL 1 DAY
            """,
            "mysql",
            500,
            30_000,
        )


def test_query_guardrails_reject_disjunctive_senshistory_time_bounds():
    with pytest.raises(IrrifarmScopeError, match="combined with AND"):
        apply_irrifarm_query_guardrails(
            """
            SELECT MBO_SN
            FROM senshistory
            WHERE SNS_DtEvent >= '2025-01-01'
               OR SNS_DtEvent < '2025-02-01'
            """,
            "mysql",
            500,
            30_000,
        )
