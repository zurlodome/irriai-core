import json
import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlglot import exp, parse_one
from sqlglot.errors import ParseError
from sqlglot.optimizer.scope import traverse_scope


SENSOR_ARCHIVE_PATTERN = "*.senshistory_[0-9][0-9][0-9][0-9]"
SENSOR_ARCHIVE_NAME = re.compile(r"senshistory_([0-9]{4})")
MAX_SENSOR_COMPARISON_YEARS = 3


class IrrifarmScopeError(ValueError):
    pass


def load_scope_policy() -> tuple[dict[str, str], set[str]]:
    raw_columns = os.environ.get("IRRIFARM_MBO_SCOPE_COLUMNS", "{}")
    try:
        parsed = json.loads(raw_columns)
    except json.JSONDecodeError as error:
        raise IrrifarmScopeError("IRRIFARM_MBO_SCOPE_COLUMNS must be a JSON object") from error
    if not isinstance(parsed, dict) or not all(
        isinstance(table, str) and isinstance(column, str) for table, column in parsed.items()
    ):
        raise IrrifarmScopeError("IRRIFARM_MBO_SCOPE_COLUMNS must map table names to column names")

    columns = {table.lower(): column for table, column in parsed.items()}
    unscoped = {
        table.strip().lower()
        for table in os.environ.get("IRRIFARM_MBO_UNSCOPED_TABLES", "").split(",")
        if table.strip()
    }
    return columns, unscoped


def apply_irrifarm_scope(
    sql: str,
    allowed_mbo_sns: list[str],
    dialect: str,
    scope_columns: dict[str, str] | None = None,
    unscoped_tables: set[str] | None = None,
    *,
    archive_years: set[int] | None = None,
    today: date | None = None,
    telemetry_sources: set[str] | None = None,
) -> str:
    columns, unscoped = (scope_columns, unscoped_tables or set()) if scope_columns is not None else load_scope_policy()
    if not columns:
        raise IrrifarmScopeError("No Irrifarm MBO scope policy is configured")

    safe_serials = _validate_serials(allowed_mbo_sns)
    sqlglot_dialect = _sqlglot_dialect(dialect)
    try:
        statement = parse_one(sql, read=sqlglot_dialect)
    except ParseError as error:
        raise IrrifarmScopeError("The SQL query could not be scoped safely") from error

    if not isinstance(statement, (exp.Select, exp.Union)):
        raise IrrifarmScopeError("Only SELECT queries are allowed for Irrifarm users")

    physical_tables = _physical_tables(statement)
    if not physical_tables:
        raise IrrifarmScopeError("The query does not reference a scoped table")

    for table in physical_tables:
        table_name = table.name.lower()
        column = columns.get(table_name)
        if column is None:
            if table_name in unscoped:
                continue
            raise IrrifarmScopeError(f"Table '{table.name}' has no Irrifarm MBO scope rule")
        if table_name == "senshistory" and archive_years is not None:
            _route_sensor_table(table, column, safe_serials, archive_years, today or italian_today(), telemetry_sources)
        else:
            _replace_with_scoped_subquery(table, column, safe_serials)

    return statement.sql(dialect=sqlglot_dialect)


def _physical_tables(statement: exp.Select | exp.Union) -> list[exp.Table]:
    return [
        source
        for scope in traverse_scope(statement)
        for _, source in scope.selected_sources.values()
        if isinstance(source, exp.Table)
    ]


def apply_irrifarm_admin_history(
    sql: str,
    archive_years: set[int],
    max_rows: int,
    timeout_ms: int,
    *,
    today: date | None = None,
    telemetry_sources: set[str] | None = None,
) -> tuple[str, int | None]:
    try:
        statement = parse_one(sql, read="mysql")
    except ParseError as error:
        raise IrrifarmScopeError("The SQL query could not be checked for historical telemetry") from error
    if not isinstance(statement, (exp.Select, exp.Union)):
        return sql, None
    tables = [table for table in _physical_tables(statement) if table.name.lower() == "senshistory"]
    if not tables:
        return sql, None
    today = today or italian_today()
    limit = _apply_query_guardrails(statement, "mysql", max_rows, timeout_ms, today)
    for table in tables:
        _route_sensor_table(table, None, [], archive_years, today, telemetry_sources)
    return statement.sql(dialect="mysql"), limit


def italian_today() -> date:
    return datetime.now(ZoneInfo("Europe/Rome")).date()


def _route_sensor_table(
    table: exp.Table,
    column: str | None,
    serials: list[str],
    archive_years: set[int],
    today: date,
    telemetry_sources: set[str] | None,
) -> None:
    select = table.find_ancestor(exp.Select)
    if table.db or table.catalog or select is None or select.args.get("joins"):
        raise IrrifarmScopeError("Use unqualified senshistory as the sole source of its SELECT")
    if any(projection.is_star for projection in select.selects):
        raise IrrifarmScopeError("Select explicit senshistory columns")
    alias = table.alias_or_name
    start, end = _sensor_window(select, alias, today)
    _validate_period_length(select, start, end)
    aliases = {item.alias.lower() for item in select.selects if item.alias}
    fields = {"SNS_DtEvent"} if column is None else {column, "SNS_DtEvent"}
    fields.update(
        field.name
        for field in select.find_all(exp.Column)
        if field.find_ancestor(exp.Select) is select
        and field.table.lower() in ("", alias.lower())
        and not field.is_star
        and not (
            not field.table
            and field.name.lower() in aliases
            and field.find_ancestor(exp.Order, exp.Group, exp.Having) is not None
        )
    )
    projections = sorted({field.lower() for field in fields})
    last_year = (end - timedelta(days=1)).year
    missing = [year for year in range(start.year, min(last_year, today.year - 1) + 1) if year not in archive_years]
    if missing:
        years = ", ".join(map(str, missing))
        raise IrrifarmScopeError(f"Historical telemetry coverage unavailable for year(s): {years}")

    branches = []
    for year in range(start.year, min(last_year, today.year) + 1):
        segment_start = max(start, date(year, 1, 1))
        segment_end = min(end, date(year + 1, 1, 1))
        source = f"senshistory_{year}" if year < today.year else "senshistory"
        branch = (
            exp.select(*(exp.column(field, quoted=True) for field in projections))
            .from_(source)
            .where(
                exp.GTE(this=exp.column("SNS_DtEvent"), expression=exp.Literal.string(segment_start.isoformat())),
                exp.LT(this=exp.column("SNS_DtEvent"), expression=exp.Literal.string(segment_end.isoformat())),
            )
        )
        if column is not None:
            branch.where(_serial_predicate(column, serials), copy=False)
        branches.append(branch)
        if telemetry_sources is not None:
            telemetry_sources.add(source)
    if not branches:
        branches.append(
            exp.select(*(exp.column(field, quoted=True) for field in projections))
            .from_("senshistory")
            .where(exp.false())
        )
    routed = branches[0]
    for branch in branches[1:]:
        routed = routed.union(branch, distinct=False)
    for current_date in list(select.find_all(exp.CurrentDate)):
        if current_date.find_ancestor(exp.Select) is select:
            current_date.replace(exp.Literal.string(today.isoformat()))
    table.replace(exp.Subquery(this=routed, alias=exp.TableAlias(this=exp.to_identifier(alias, quoted=True))))


def _sensor_window(select: exp.Select, alias: str, today: date | None) -> tuple[date, date]:
    where = select.args.get("where")
    bounds: dict[str, list[date]] = {"start": [], "end": []}
    if where is not None:
        for predicate in _where_conjuncts(where.this):
            if not isinstance(predicate, (exp.GTE, exp.LT)):
                continue
            left = predicate.this
            if not _is_time_column(left) or (left.table and left.table.lower() != alias.lower()):
                continue
            bound = _static_date(predicate.expression, today, calendar_only=True)
            if bound is None:
                raise IrrifarmScopeError("Use calendar dates or CURRENT_DATE day intervals for senshistory")
            bounds["start" if isinstance(predicate, exp.GTE) else "end"].append(bound)
    if not bounds["start"] or not bounds["end"]:
        raise IrrifarmScopeError("Put both lower and upper SNS_DtEvent bounds in the senshistory WHERE (>= and <)")
    start, end = max(bounds["start"]), min(bounds["end"])
    if end <= start:
        raise IrrifarmScopeError("Choose a non-empty senshistory date interval")
    return start, end


def _where_conjuncts(expression: exp.Expression):
    expression = expression.unnest()
    if isinstance(expression, exp.And):
        yield from _where_conjuncts(expression.this)
        yield from _where_conjuncts(expression.expression)
    else:
        yield expression


def apply_irrifarm_query_guardrails(
    sql: str,
    dialect: str,
    max_rows: int,
    timeout_ms: int,
    *,
    today: date | None = None,
) -> tuple[str, int]:
    sqlglot_dialect = _sqlglot_dialect(dialect)
    try:
        statement = parse_one(sql, read=sqlglot_dialect)
    except ParseError as error:
        raise IrrifarmScopeError("The SQL query could not be guarded safely") from error

    if not isinstance(statement, (exp.Select, exp.Union)):
        raise IrrifarmScopeError("Only SELECT queries are allowed for Irrifarm users")

    applied_limit = _apply_query_guardrails(statement, sqlglot_dialect, max_rows, timeout_ms, today)
    return statement.sql(dialect=sqlglot_dialect), applied_limit


def _apply_query_guardrails(
    statement: exp.Select | exp.Union, dialect: str, max_rows: int, timeout_ms: int, today: date | None
) -> int:
    if max_rows <= 0:
        raise IrrifarmScopeError("IRRIFARM_MAX_QUERY_ROWS must be positive")
    if timeout_ms <= 0:
        raise IrrifarmScopeError("IRRIFARM_QUERY_TIMEOUT_MS must be positive")

    _validate_senshistory_period(statement, today)

    existing_limit = _literal_row_limit(statement)
    applied_limit = min(existing_limit, max_rows) if existing_limit else max_rows
    if existing_limit is None or existing_limit > max_rows:
        statement.limit(max_rows, copy=False)

    if dialect == "mysql":
        _set_mysql_execution_timeout(statement, timeout_ms)

    return applied_limit


def _validate_senshistory_period(statement: exp.Select | exp.Union, today: date | None) -> None:
    tables = [table for table in _physical_tables(statement) if table.name.lower() == "senshistory"]
    if not tables:
        return

    for table in tables:
        select = table.find_ancestor(exp.Select)
        if select is not None and (where := select.args.get("where")) is not None:
            _validate_sensor_serial_filter(where)

    time_column = "sns_dtevent"
    for disjunction in statement.find_all(exp.Or):
        if any(column.name.lower() == time_column for column in disjunction.find_all(exp.Column)):
            raise IrrifarmScopeError("senshistory time bounds must be combined with AND")

    if len(tables) > 1:
        _validate_year_comparison(tables, today)
        return

    lower_bounds: list[date] = []
    upper_bounds: list[date] = []
    has_lower_bound = False
    has_upper_bound = False

    for predicate in statement.walk():
        if isinstance(predicate, exp.Between) and _is_time_column(predicate.this):
            has_lower_bound = has_upper_bound = True
            if lower := _static_date(predicate.args.get("low"), today):
                lower_bounds.append(lower)
            if upper := _static_date(predicate.args.get("high"), today):
                upper_bounds.append(upper)
            continue

        if not isinstance(predicate, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
            continue

        left, right = predicate.this, predicate.expression
        if _is_time_column(left):
            is_lower = isinstance(predicate, (exp.GT, exp.GTE))
            value = right
        elif _is_time_column(right):
            is_lower = isinstance(predicate, (exp.LT, exp.LTE))
            value = left
        else:
            continue

        if is_lower:
            has_lower_bound = True
            if bound := _static_date(value, today):
                lower_bounds.append(bound)
        else:
            has_upper_bound = True
            if bound := _static_date(value, today):
                upper_bounds.append(bound)

    if not has_lower_bound or not has_upper_bound:
        raise IrrifarmScopeError("senshistory queries require both lower and upper SNS_DtEvent bounds")

    if not lower_bounds or not upper_bounds:
        raise IrrifarmScopeError("senshistory time bounds must use fixed dates or CURRENT_DATE day intervals")

    _validate_period_length(statement, max(lower_bounds), min(upper_bounds))


def _validate_sensor_serial_filter(where: exp.Where) -> None:
    for condition in where.find_all(exp.EQ, exp.In):
        column = condition.this
        if isinstance(condition, exp.EQ) and isinstance(condition.expression, exp.Column):
            column = condition.expression
        if not isinstance(column, exp.Column) or column.name.lower() != "mbo_sn":
            continue
        for value in condition.find_all(exp.Literal):
            if value.is_string and re.fullmatch(r"<[^<>]+>", value.this.strip()):
                raise IrrifarmScopeError(
                    "Unresolved MBO_SN placeholder. Use the exact controller serial supplied in the question."
                )


def _validate_year_comparison(tables: list[exp.Table], today: date | None) -> None:
    if len(tables) > MAX_SENSOR_COMPARISON_YEARS:
        raise IrrifarmScopeError(f"Compare at most {MAX_SENSOR_COMPARISON_YEARS} senshistory years per query")
    years: set[int] = set()
    common_union = None
    expected_aliases: list[str] | None = None
    for table in tables:
        select = table.find_ancestor(exp.Select)
        if (
            select is None
            or any(select.args.get(key) for key in ("joins", "group", "having", "distinct", "limit", "offset", "order"))
            or any(node is not select for node in select.find_all(exp.Window, exp.Subquery, exp.Select))
        ):
            raise IrrifarmScopeError("Each comparison year must produce one aggregate row")
        union = select.parent
        if not isinstance(union, exp.Union):
            raise IrrifarmScopeError("Combine yearly aggregates with UNION ALL")
        while isinstance(union.parent, exp.Union):
            union = union.parent
        if common_union is None:
            common_union = union
        elif union is not common_union:
            raise IrrifarmScopeError("Combine yearly aggregates in a single UNION ALL")

        aliases = [item.alias.lower() for item in select.selects]
        if (
            not all(aliases)
            or len(set(aliases)) != len(aliases)
            or (expected_aliases is not None and aliases != expected_aliases)
        ):
            raise IrrifarmScopeError("Use the same explicit output aliases in every comparison branch")
        expected_aliases = aliases
        start, end = _sensor_window(select, table.alias_or_name, today)
        if start.year != (end - timedelta(days=1)).year or start.year in years:
            raise IrrifarmScopeError("Each comparison branch must cover a different calendar year")
        years.add(start.year)
        label = next((item.unalias() for item in select.selects if item.alias.lower() == "period_year"), None)
        if not isinstance(label, exp.Literal) or label.this != str(start.year):
            raise IrrifarmScopeError("Use the branch calendar year as the literal period_year")
        if not any(item.find(exp.AggFunc) for item in select.selects) or any(
            column.find_ancestor(exp.AggFunc) is None for item in select.selects for column in item.find_all(exp.Column)
        ):
            raise IrrifarmScopeError("Use aggregate metrics only for comparisons across years")
    if common_union is None or any(union.args.get("distinct") for union in common_union.find_all(exp.Union)):
        raise IrrifarmScopeError("Combine yearly aggregates with UNION ALL")
    if len(list(common_union.find_all(exp.Select))) != len(tables):
        raise IrrifarmScopeError("Each UNION ALL branch must aggregate senshistory")


def _validate_period_length(statement: exp.Select | exp.Union, period_start: date, period_end: date) -> None:
    period = period_end - period_start
    if period > timedelta(days=366):
        raise IrrifarmScopeError("senshistory queries cannot span more than 366 days; narrow the period")
    if _returns_raw_rows(statement) and period > timedelta(days=7):
        raise IrrifarmScopeError(
            "raw senshistory queries cannot span more than 7 days; aggregate the data or narrow the period"
        )


def _is_time_column(expression: exp.Expression | None) -> bool:
    return isinstance(expression, exp.Column) and expression.name.lower() == "sns_dtevent"


def _static_date(
    expression: exp.Expression | None, today: date | None = None, *, calendar_only: bool = False
) -> date | None:
    if isinstance(expression, exp.Literal) and expression.is_string:
        try:
            value = expression.this.strip()
            if calendar_only and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                return None
            return date.fromisoformat(value[:10])
        except (TypeError, ValueError):
            return None
    if isinstance(expression, exp.CurrentDate):
        return today or italian_today()
    if isinstance(expression, (exp.Add, exp.Sub)):
        base = _static_date(expression.this, today, calendar_only=calendar_only)
        interval = expression.expression
        if base is None or not isinstance(interval, exp.Interval):
            return None
        delta = _day_delta(interval.this, interval.args.get("unit"))
        if delta is None:
            return None
        return base + delta if isinstance(expression, exp.Add) else base - delta
    if isinstance(expression, (exp.DateAdd, exp.DateSub)):
        base = _static_date(expression.this, today, calendar_only=calendar_only)
        delta = _day_delta(expression.expression, expression.args.get("unit"))
        if base is None or delta is None:
            return None
        return base + delta if isinstance(expression, exp.DateAdd) else base - delta
    return None


def _day_delta(amount: exp.Expression | None, unit: exp.Expression | None) -> timedelta | None:
    if not isinstance(unit, exp.Var) or unit.name.upper() != "DAY":
        return None
    if not isinstance(amount, exp.Literal):
        return None
    try:
        return timedelta(days=int(amount.this))
    except (TypeError, ValueError):
        return None


def _returns_raw_rows(statement: exp.Select | exp.Union) -> bool:
    if next(statement.find_all(exp.Group), None) is not None:
        return False
    return not any(aggregate.find_ancestor(exp.Window) is None for aggregate in statement.find_all(exp.AggFunc))


def _replace_with_scoped_subquery(table: exp.Table, column: str, serials: list[str]) -> None:
    alias = table.alias_or_name
    source = table.copy()
    source.set("alias", None)

    scoped = exp.select("*").from_(source).where(_serial_predicate(column, serials))
    table.replace(
        exp.Subquery(
            this=scoped,
            alias=exp.TableAlias(this=exp.to_identifier(alias)),
        )
    )


def _serial_predicate(column: str, serials: list[str]) -> exp.Expression:
    if not serials:
        return exp.false()
    return exp.In(this=exp.column(column), expressions=[exp.Literal.string(serial) for serial in serials])


def _validate_serials(values: list[str]) -> list[str]:
    if len(values) > 5000:
        raise IrrifarmScopeError("Too many Irrifarm MBO serials")
    normalized: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise IrrifarmScopeError("Invalid Irrifarm MBO serial")
        serial = value.strip()
        if not serial or len(serial) > 128 or any(ord(char) < 32 for char in serial):
            raise IrrifarmScopeError("Invalid Irrifarm MBO serial")
        normalized.append(serial)
    return sorted(set(normalized))


def _literal_row_limit(statement: exp.Select | exp.Union) -> int | None:
    limit = statement.args.get("limit")
    if not isinstance(limit, exp.Limit) or not isinstance(limit.expression, exp.Literal):
        return None
    if limit.expression.is_string:
        return None
    try:
        value = int(limit.expression.name)
    except ValueError:
        return None
    return value if value > 0 else None


def _set_mysql_execution_timeout(statement: exp.Select | exp.Union, timeout_ms: int) -> None:
    target = statement
    while isinstance(target, exp.Union):
        target = target.this
    if not isinstance(target, exp.Select):
        return

    existing_hint = target.args.get("hint")
    expressions = (
        [
            expression
            for expression in existing_hint.expressions
            if not (isinstance(expression, exp.Anonymous) and expression.name.upper() == "MAX_EXECUTION_TIME")
        ]
        if isinstance(existing_hint, exp.Hint)
        else []
    )
    expressions.append(
        exp.Anonymous(
            this="MAX_EXECUTION_TIME",
            expressions=[exp.Literal.number(timeout_ms)],
        )
    )
    target.set("hint", exp.Hint(expressions=expressions))


def _sqlglot_dialect(dialect: str) -> str:
    return {"mssql": "tsql", "postgresql": "postgres"}.get(dialect, dialect)
