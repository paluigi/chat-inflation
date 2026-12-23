"""Deterministic read-only SQL validation and row-limit enforcement (DuckDB dialect).

Ported from chatdb (MIT, Luigi Palumbo): every SQL statement produced by the LLM is
parsed with sqlglot and must be exactly one read-only query whose outer LIMIT does not
exceed the configured cap. The guard keeps the model honest — the data is public, so
this is about correctness and cost, not secrecy.
"""

import re

import sqlglot
from sqlglot import exp

DIALECT = "duckdb"


class GuardrailViolationError(ValueError):
    """Raised when SQL fails read-only or structure validation."""


_FORBIDDEN_NODE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Alter",
    "TruncateTable",
    "Create",
    "Command",
    "Grant",
    "Revoke",
    "Into",
    "Copy",
    "LoadData",
    "Merge",
    "Replace",
    "Set",
    "Pragma",
    "Attach",
    "Detach",
    "Export",
    "Use",
)
FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = tuple(
    cls for name in _FORBIDDEN_NODE_NAMES if isinstance(cls := getattr(exp, name, None), type)
)

_FENCE_RE = re.compile(r"```[a-zA-Z]*\s*(.*?)\s*```", re.DOTALL)


def strip_markdown_fences(raw: str) -> str:
    if "```" in raw:
        match = _FENCE_RE.search(raw)
        if match:
            return match.group(1).strip()
        return raw.replace("```", "").strip()
    return raw.strip()


def _iter_nodes(expression: exp.Expression):
    for item in expression.walk():
        yield item[0] if isinstance(item, tuple) else item


def _single_statement(sql: str) -> exp.Expression:
    statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    if not statements:
        raise GuardrailViolationError("No SQL statement found.")
    if len(statements) != 1:
        raise GuardrailViolationError(f"Expected exactly one SQL statement, got {len(statements)}.")
    return statements[0]


def _as_query(root: exp.Expression) -> exp.Expression:
    if isinstance(root, exp.Subquery):
        root = root.this
    if not isinstance(root, (exp.Select, exp.Union)):
        raise GuardrailViolationError(
            f"Only read-only SELECT queries are allowed, got {type(root).__name__}."
        )
    return root


def _enforce_limit(query: exp.Expression, max_rows: int) -> exp.Expression:
    limit_node = query.args.get("limit")
    if isinstance(limit_node, exp.Limit):
        value = limit_node.expression
        if isinstance(value, exp.Literal) and value.is_int and int(value.this) <= max_rows:
            return query
    try:
        return query.limit(max_rows)
    except AttributeError:
        raise GuardrailViolationError("Could not attach a LIMIT to this query.") from None


def validate_and_bound_sql(raw_sql: str, max_rows: int) -> str:
    """Validate ``raw_sql`` as a single read-only query; return it with LIMIT ≤ ``max_rows``."""
    sql = strip_markdown_fences(raw_sql)
    try:
        root = _single_statement(sql)
    except sqlglot.errors.ParseError as error:
        raise GuardrailViolationError(f"Could not parse SQL: {error}") from error
    query = _as_query(root)
    for node in _iter_nodes(query):
        if isinstance(node, FORBIDDEN_NODES):
            raise GuardrailViolationError(
                f"Forbidden SQL construct {type(node).__name__}: {node.sql(dialect=DIALECT)!r}. "
                "Only read-only SELECT queries are allowed."
            )
    bounded = _enforce_limit(query, max_rows)
    return bounded.sql(dialect=DIALECT, pretty=False)
