"""What some ODBC sources need done differently, in the calls the connector makes for its catalog.

ODBC's own catalog functions come first. These are the exceptions, each for a fault or a cost that was met:

* The chosen schemas are asked for by name. Asked for everything, a source lists its own thousands of objects too: SQL Server takes
  minutes, and Oracle, which has no catalogs to narrow it by, may not finish.
* A SQLite driver whose SQLColumns fails (OpenLink's 9.0: "Column type out of range") is answered for by SQLite itself, in SQL.
* So is MySQL's driver, for the keys and columns of a table whose name needs quotes, such as ``order details``: it leaves them out.
* PostgreSQL's view definitions are fetched in short pieces. A driver may never return one of some thousand characters in one go
  (OpenLink's 8.0 does not).
"""

from __future__ import annotations

import re
from typing import Any

import pandas as pd
import pyodbc

# The accounts that come with Oracle. Its own list of them (ALL_USERS.ORACLE_MAINTAINED) counts the sample schemas in, HR among them.
ORACLES_OWN = {
    "ANONYMOUS", "APPQOSSYS", "AUDSYS", "CTXSYS", "DBSFWUSER", "DBSNMP", "DGPDB_INT", "DIP", "DVF", "DVSYS", "GGSYS", "GGSHAREDCAP", "GSMADMIN_INTERNAL", "GSMCATUSER", "GSMROOTUSER", "GSMUSER",
    "LBACSYS", "MDDATA", "MDSYS", "OJVMSYS", "OLAPSYS", "ORACLE_OCM", "ORDDATA", "ORDPLUGINS", "ORDSYS", "OUTLN", "PUBLIC", "REMOTE_SCHEDULER_AGENT", "SI_INFORMTN_SCHEMA", "SYS", "SYS$UMF",
    "SYSBACKUP", "SYSDG", "SYSKM", "SYSRAC", "SYSTEM", "WMSYS", "XDB", "XS$NULL"}
COLUMNS = ("SELECT m.name, p.cid, p.name, p.type, p.\"notnull\", p.dflt_value FROM sqlite_master m, pragma_table_info(m.name) p "
           "WHERE m.type IN ('table', 'view') ORDER BY m.name, p.cid")
# SQL's codes for the types, by how SQLite itself reads a declared one: the first of these words in it decides.
_CODES = (("INT", 4), ("CHAR", 12), ("CLOB", -1), ("TEXT", -1), ("BLOB", -4), ("REAL", 7), ("FLOA", 8), ("DOUB", 8), ("BOOL", -7), ("TIMESTAMP", 93), ("DATETIME", 93), ("DATE", 91), ("NUM", 2), ("DEC", 3))


def own_schemas(db: Any) -> list[str]:
    """The schemas of a source with no catalogs, without those that come with the engine."""
    rows = db._catalog_rows("tables", probe=True, catalog="", schema="%", table="")
    names = sorted({str(r[1]).rstrip("\x00") for r in rows if r[1]}, key=str.casefold)
    if "oracle" in (db.dbms_name or "").casefold():
        names = [n for n in names if n not in ORACLES_OWN and not n.startswith(("APEX_", "FLOWS_"))]
    return names


def _like(pattern: str | None, escape: str) -> re.Pattern[str]:
    """An ODBC search pattern as a regular expression."""
    out, at, text = "", 0, pattern if pattern is not None else "%"
    while at < len(text):
        if escape and text.startswith(escape, at) and at + len(escape) < len(text):
            at += len(escape)
            out += re.escape(text[at])
        else:
            out += {"%": ".*", "_": "."}.get(text[at], re.escape(text[at]))
        at += 1
    return re.compile(out + r"\Z", re.I | re.S)


def _sqlite_columns(db: Any, catalog: str | None, table: str | None) -> list[tuple[Any, ...]]:
    """SQLite's columns in the shape of SQLColumns, as SQLite's own table_info tells them."""
    wanted, out = _like(table, db._search_escape), []
    for name, number, column, declared, required, default in db.execute(COLUMNS).itertuples(index=False):
        if not wanted.match(name):
            continue
        said = str(declared or "").strip()
        size = re.search(r"\((\d+)(?:\s*,\s*(\d+))?\)", said)
        kind = said.upper() or "BLOB"  # as SQLite takes a column with no type
        code = next((c for word, c in _CODES if word in kind), 2)
        needed = bool(int(required or 0))
        out.append((catalog or db._catalog, None, name, column, code, kind, int(size[1]) if size else None, None, int(size[2]) if size and size[2] else None, None,
                    0 if needed else 1, None, None if default is None else str(default), code, None, None, int(number) + 1, "NO" if needed else "YES"))
    return out


def _mysql_columns(db: Any, names: dict[str, Any], known: list[Any]) -> list[tuple[Any, ...]]:
    """The columns of those tables that MySQL has and its driver said nothing about, in the shape of SQLColumns."""
    here, wanted, told = names.get("catalog") or db._catalog, _like(names.get("table"), db._search_escape), {str(r[2]).rstrip("\x00").casefold() for r in known}
    found = db.execute("SELECT table_name, column_name, data_type, character_maximum_length, numeric_precision, numeric_scale, is_nullable, column_default, ordinal_position "
                       "FROM information_schema.columns WHERE table_schema = ? ORDER BY table_name, ordinal_position", [here])
    return [(here, None, table, column, next((c for word, c in _CODES if word in str(kind).upper()), 12), str(kind).upper(), _number(length) or _number(precision), None, _number(scale), None,
             0 if str(nullable).upper() == "NO" else 1, None, default, None, None, None, int(n), nullable)
            for table, column, kind, length, precision, scale, nullable, default, n in found.itertuples(index=False) if table.casefold() not in told and wanted.match(table)]


def _number(value: Any) -> int | None:
    return None if value is None or value != value else int(value)


def _mysql_keys(db: Any, function: str, names: dict[str, Any]) -> list[tuple[Any, ...]]:
    """MySQL's keys in the shape of SQLPrimaryKeys or SQLForeignKeys, from its information_schema."""
    here = names.get("catalog") or names.get("foreignCatalog") or db._catalog
    if function == "primaryKeys":
        found = db.execute("SELECT column_name, ordinal_position FROM information_schema.key_column_usage WHERE constraint_name = 'PRIMARY' AND table_schema = ? AND table_name = ? "
                           "ORDER BY ordinal_position", [here, names["table"]])
        return [(here, None, names["table"], column, int(n), "PRIMARY") for column, n in found.itertuples(index=False)]
    outgoing = "foreignTable" in names
    found = db.execute("SELECT referenced_table_schema, referenced_table_name, referenced_column_name, table_schema, table_name, column_name, ordinal_position, constraint_name "
                       f"FROM information_schema.key_column_usage WHERE referenced_table_name IS NOT NULL AND {'' if outgoing else 'referenced_'}table_schema = ? "
                       f"AND {'' if outgoing else 'referenced_'}table_name = ? ORDER BY table_name, constraint_name, ordinal_position", [here, names["foreignTable"] if outgoing else names["table"]])
    return [(a, None, b, c, d, None, e, f, int(n), None, None, name, "PRIMARY", None) for a, b, c, d, e, f, n, name in found.itertuples(index=False)]


PIECE = 1000


def postgres_views(db: Any, timeout_s: float | None = None) -> Any:
    """Schema, name and definition of each view that is not PostgreSQL's own, put together from pieces."""
    rows: dict[tuple[str, str], str] = {}
    found = db_execute(db)(
        f"SELECT schemaname, viewname, CAST(substr(definition, k * {PIECE} + 1, {PIECE}) AS varchar({PIECE})) AS piece FROM pg_catalog.pg_views, generate_series(0, 200) k "
        f"WHERE schemaname NOT IN ('pg_catalog', 'information_schema') AND k * {PIECE} < length(definition) ORDER BY schemaname, viewname, k", timeout_s=timeout_s)
    for schema, name, piece in found.itertuples(index=False):
        rows[(schema, name)] = rows.get((schema, name), "") + str(piece or "")
    return pd.DataFrame([(*view, text) for view, text in rows.items()], columns=["table_schema", "table_name", "view_definition"])


def db_execute(db: Any) -> Any:
    """The connector's own ``execute``, whether or not it was adapted."""
    return getattr(db, "_plain_execute", db.execute)


def adapt(db: Any, schemas: list[str] | None = None) -> Any:
    """Have *db* ask its source in ways that work. *schemas* are those chosen; none means all."""
    ask = db._catalog_rows

    def chosen(function: str, names: dict[str, Any]) -> list[Any] | None:
        """The rows of the chosen schemas, asked for one by one, or None if they have to be asked for together."""
        if not db._has_schemas or names.get("schema") not in (None, "%") or names.get("table") not in (None, "%"):
            return None
        if db._catalog:
            # A table with no schema goes by its catalog's name, and no schema of that name would find it.
            if not schemas or db._catalog.casefold() in {n.casefold() for n in schemas}:
                return None
        elif "catalog" in names:
            return None
        out: list[Any] = []
        for name in schemas or own_schemas(db):
            escaped = db._pattern(name)
            rows = ask(function, **{**names, "schema": escaped})
            out += rows if rows or escaped == name else ask(function, **{**names, "schema": name})  # a driver may take it literally
        return out if out or not db._catalog else None

    def rows(function: str, *, probe: bool = False, **names: Any) -> list[Any]:
        found = answered(function, probe, names)
        if function == "columns" and "mysql" in (db.dbms_name or "").casefold():
            found = [*found, *_mysql_columns(db, names, found)]
        return found

    def answered(function: str, probe: bool, names: dict[str, Any]) -> list[Any]:
        if function in ("tables", "columns") and not probe and (found := chosen(function, names)) is not None:
            return found
        try:
            return ask(function, probe=probe, **names)
        except pyodbc.Error as exc:
            engine, state = (db.dbms_name or "").casefold(), str(exc.args[0] if exc.args else "")
            if state.startswith("08"):
                raise
            if function == "columns" and "sqlite" in engine:
                return _sqlite_columns(db, names.get("catalog"), names.get("table"))
            if function in ("primaryKeys", "foreignKeys") and state == "42000" and ("mysql" in engine or "mariadb" in engine):
                return _mysql_keys(db, function, names)
            raise

    db._catalog_rows = rows
    if "postgres" in (db.dbms_name or "").casefold():
        plain = db._plain_execute = db.execute

        def execute(sql: str, parameters: Any = None, *, timeout_s: float | None = None) -> Any:
            if re.match(r"SELECT table_schema, table_name, view_definition\b.*\binformation_schema\W+views\W*$", sql, re.S):
                return postgres_views(db, timeout_s)
            return plain(sql, parameters, timeout_s=timeout_s)

        db.execute = execute
    return db
