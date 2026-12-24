#!/usr/bin/env python3
"""Interactive demo: Auto-Ontology's ODBC connector, driven from a browser.

A small local server (standard library only) in front of the real connector
(`auto_ontology.connectors.odbc.ODBCDatabase`) and the real catalog-extraction
step of the ingestion pipeline (`extract_tabular_db_data`). The page lets you pick
a DSN (or a File DSN, or a direct driver connection), a catalog and schemas, browse
what the driver reports, run read-only SQL, see what ingestion would receive, and
get a deterministic draft ontology as Turtle, with terms reused from other ontologies
named by IRI. If the source is Virtuoso, the R2RML mapping can be published there as
RDF Views, which is the one thing the page writes, and only when asked to.

Run it through `run_iodbc.sh` to use pyodbc built against iODBC. Binds to
127.0.0.1 only. Passwords are held in memory for the session and never returned to
the page; the stored local credential is only offered for DSNs that resolve to
localhost, so it cannot be sent to a remote server.
"""

from __future__ import annotations

import argparse
import contextlib
import configparser
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import replace
from importlib import metadata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "auto-ontology"))

import pandas as pd  # noqa: E402
import pyodbc  # noqa: E402
import sqlglot  # noqa: E402
import yaml  # noqa: E402
from sqlglot import exp  # noqa: E402

from auto_ontology.catalog.extract import extract_tabular_db_data  # noqa: E402
from auto_ontology.connectors.base import StatementTimeout  # noqa: E402
from auto_ontology.connectors.connection_string_factory import (  # noqa: E402
    build_connection_string,
)
from auto_ontology.connectors.odbc import ODBCConfigurationError  # noqa: E402
from auto_ontology.connectors.registry import (  # noqa: E402
    create_connector,
    redact_connection_string,
)
from auto_ontology.semantic.deterministic import to_term_name  # noqa: E402
import attach  # noqa: E402
import edits  # noqa: E402
import jobs  # noqa: E402
import linkeddata  # noqa: E402
import sources  # noqa: E402
import metadata as virtuoso_metadata  # noqa: E402
import ontologies  # noqa: E402
import r2rml  # noqa: E402
import rules  # noqa: E402
import selection  # noqa: E402
import tbox  # noqa: E402
import twothings  # noqa: E402
from ossie_nvidia_auto_ontology import (  # noqa: E402
    convert_auto_ontology_to_ossie,
    convert_auto_ontology_to_ossie_ontology,
)

# Optional: the name of a macOS Keychain item (account = your user name) holding a local DBA password.
# Unset by default, so no stored credential is offered. It is only ever used for sources on localhost.
KEYCHAIN_SERVICE = os.environ.get("ODBC_DEMO_KEYCHAIN_SERVICE", "")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
ROW_CAP = 1000

USER_INIS = [
    os.environ.get("ODBCINI", ""),
    "~/Library/ODBC/odbc.ini",
    "~/.odbc.ini",
]
SYSTEM_INIS = [
    os.environ.get("SYSODBCINI", ""),
    os.environ.get("ODBCSYSINI", "") and os.path.join(os.environ["ODBCSYSINI"], "odbc.ini"),
    "/Library/ODBC/odbc.ini",
    "/opt/homebrew/etc/odbc.ini",
    "/usr/local/etc/odbc.ini",
    "/etc/odbc.ini",
]


# ---------------------------------------------------------------------------
# Environment: which driver manager, which DSNs
# ---------------------------------------------------------------------------


def driver_manager() -> dict[str, Any]:
    """Which driver manager this pyodbc is linked to, read off the binary."""
    linked = ""
    try:
        linked = subprocess.run(
            ["otool", "-L", pyodbc.__file__], capture_output=True, text=True, timeout=5
        ).stdout
    except Exception:  # noqa: BLE001 - not macOS, or no otool
        pass
    if "iODBC" in linked or "iodbc" in linked:
        name = "iODBC"
    elif "libodbc" in linked:
        name = "unixODBC"
    else:
        name = "unknown"
    return {
        "name": name,
        "pyodbc": pyodbc.version,
        "pyodbc_file": pyodbc.__file__,
        "sqlwchar_size": pyodbc.SQLWCHAR_SIZE,
        "app_unicode_type": os.environ.get("ODBC_APP_UNICODE_TYPE"),
    }


def _read_ini(path: str) -> dict[str, dict[str, str]]:
    path = os.path.expanduser(path)
    if not path or not os.path.isfile(path):
        return {}
    parser = configparser.ConfigParser(
        strict=False, interpolation=None, delimiters=("=",), comment_prefixes=(";", "#")
    )
    try:
        parser.read(path, encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError):
        return {}
    return {name.casefold(): dict(parser[name]) for name in parser.sections()}


def dsn_catalog() -> list[dict[str, Any]]:
    """Every DSN the driver manager reports, with its scope and whether it is local."""
    user = [(p, _read_ini(p)) for p in USER_INIS if p]
    system = [(p, _read_ini(p)) for p in SYSTEM_INIS if p]

    def lookup(name: str) -> tuple[str, dict[str, str]]:
        key = name.casefold()
        for scope, files in (("user", user), ("system", system)):
            for _, sections in files:
                if key in sections:
                    return scope, sections[key]
        return "?", {}

    seen: dict[str, dict[str, Any]] = {}
    for name, driver in sorted(pyodbc.dataSources().items(), key=lambda kv: kv[0].islower()):
        key = name.casefold()
        if key in seen:
            continue
        scope, attrs = lookup(name)
        address = attrs.get("address") or attrs.get("host") or attrs.get("server") or ""
        host = re.split(r"[:,]", address)[0].strip().casefold() if address else ""
        seen[key] = {
            "name": name,
            "driver": driver,
            "scope": scope,
            "address": address,
            "local": host in LOCAL_HOSTS,
            "virtuoso": "virtuoso" in driver.casefold(),
        }
    return sorted(seen.values(), key=lambda d: (not d["local"], not d["virtuoso"], d["name"].casefold()))


def _host_of(address: str) -> str:
    return re.split(r"[:,]", address.strip())[0].strip().casefold() if address else ""


def source_is_local(form: dict[str, Any]) -> bool:
    """Whether the connection target resolves to localhost, for any of the three forms."""
    kind = form.get("kind", "dsn")
    if kind == "dsn":
        entry = next((d for d in dsn_catalog() if d["name"].casefold() == (form.get("dsn") or "").casefold()), None)
        return bool(entry and entry["local"])
    if kind == "filedsn":
        sections = _read_ini(form.get("filedsn") or "")
        attrs = sections.get("odbc", {})
        return _host_of(attrs.get("address") or attrs.get("host") or attrs.get("server") or "") in LOCAL_HOSTS
    for line in (form.get("attributes") or "").splitlines():
        key, _, value = line.partition("=")
        if key.strip().casefold() in ("host", "address", "server"):
            return _host_of(value) in LOCAL_HOSTS
    return False


def stored_credential() -> str | None:
    """The stored local dba password from the macOS Keychain, or None."""
    if not KEYCHAIN_SERVICE:
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", os.environ.get("USER", ""), "-w"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:  # noqa: BLE001
        return None
    value = out.stdout.strip()
    return value if out.returncode == 0 and value else None


def stored_credential_available() -> bool:
    if not KEYCHAIN_SERVICE:
        return False
    try:
        return (
            subprocess.run(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", os.environ.get("USER", "")],
                capture_output=True,
                timeout=10,
            ).returncode
            == 0
        )
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------


def jsonable(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "item") and not isinstance(value, (bytes, bytearray, memoryview)):
        try:  # numpy scalars (np.bool_, np.int64, ...) become plain Python values
            value = value.item()
        except (ValueError, TypeError):
            pass
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    if isinstance(value, str):
        return value.rstrip("\x00")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return "0x" + raw[:16].hex() + ("..." if len(raw) > 16 else "")
    return str(value)


def frame_rows(frame: pd.DataFrame, limit: int) -> dict[str, Any]:
    columns = [str(c) for c in frame.columns]
    rows = [[jsonable(v) for v in row] for row in frame.head(limit).itertuples(index=False, name=None)]
    return {"columns": columns, "rows": rows, "rowCount": len(frame), "truncated": len(frame) > limit}


# ---------------------------------------------------------------------------
# Session: one live connection and its cached catalog
# ---------------------------------------------------------------------------


class Session:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.db: Any = None
        self.full: dict[str, Any] = {}  # all that ingestion read
        self.data: dict[str, Any] = {}  # the tables chosen from it, which is what everything else works on
        self.picked: set[selection.Name] = set()  # empty means all
        self.keys: dict[selection.Name, list[str]] = {}  # chosen for tables and views that declare none
        self.key_checks: dict[Any, dict[str, str]] = {}
        self.meta: dict[str, Any] = {}
        self.extract_seconds = 0.0
        self.form: dict[str, Any] = {}  # how it was opened, for the publisher's own connection
        self.cache: dict[str, Any] = {}
        self.target: dict[str, Any] = {}  # the Virtuoso server to publish in, if the source is another database

    def close(self) -> None:
        if self.db is not None:
            try:
                self.db.close()
            except Exception:  # noqa: BLE001
                pass
        self.db, self.full, self.data, self.meta, self.form, self.cache = None, {}, {}, {}, {}, {}
        self.picked, self.keys, self.key_checks, self.target = set(), {}, {}, {}


SESSION = Session()


class Navigator:
    """The object lookups' connections: one per catalog used, because a connector covers one catalog.

    Separate from SESSION, which holds the catalog as ingestion reads it. Each lookup asks the driver only for
    what the catalog and schema chosen so far cover.
    """

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.form: dict[str, Any] = {}
        self.home = ""
        self.default = ""  # home, when the source chose it rather than the user
        self.dbs: dict[str, Any] = {}

    def close(self) -> None:
        for db in self.dbs.values():
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
        self.form, self.home, self.default, self.dbs = {}, "", "", {}

    def db(self, catalog: str) -> Any:
        """The connector for *catalog*, opened on first use. The caller holds the lock."""
        if not self.dbs:
            raise ApiError("Connect first.", 409, "NotConnected")
        if catalog not in self.dbs:
            others = [name for name in self.dbs if name != self.home]
            if len(others) >= 5:
                self.dbs.pop(others[0]).close()
            self.dbs[catalog], _ = build_connector(self.form, catalog=catalog or None, schemas=None, label=f"lookup-{catalog or 'default'}")
        return self.dbs[catalog]


NAV = Navigator()


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400, kind: str = "Error") -> None:
        super().__init__(message)
        self.status, self.kind = status, kind


def build_connector(form: dict[str, Any], *, catalog: str | None, schemas: list[str] | None, label: str):
    """Build a connector from the page's form with the project's own factory."""
    kind = form.get("kind", "dsn")
    connection: dict[str, Any] = {"type": "odbc", "database": label}
    if kind == "dsn":
        connection["dsn"] = (form.get("dsn") or "").strip()
    elif kind == "filedsn":
        connection["filedsn"] = (form.get("filedsn") or "").strip()
    elif kind == "driver":
        connection["driver"] = (form.get("driver") or "").strip()
    else:
        raise ApiError(f"Unknown connection kind {kind!r}")
    attributes = (form.get("attributes") or "").strip()
    if attributes:
        connection["attributes"] = attributes
    if catalog:
        connection["catalog"] = catalog
    if (form.get("dialect") or "").strip():
        connection["dialect"] = form["dialect"].strip()

    user = (form.get("user") or "").strip()
    password = form.get("password") or ""
    if form.get("useStored"):
        if not source_is_local(form):
            raise ApiError("The stored credential is only available for a source that points at localhost.")
        password = stored_credential() or ""
        if not password:
            raise ApiError("No stored local credential was found in the Keychain.")
        user = user or "dba"
    if user:
        connection["user"] = user
    if password:
        connection["password"] = password
    try:
        url = build_connection_string(connection)
        db = create_connector(url, schemas=schemas or None)
        db.conn = jobs.Connection(db.conn)
        sources.adapt(db, schemas)
        try:
            jobs.checkpoint()  # opening a connection cannot be cut short, so it may have been cancelled meanwhile
        except jobs.Cancelled:
            db.close()
            raise
        return db, redact_connection_string(url)
    except ODBCConfigurationError as exc:
        raise ApiError(str(exc), 400, "ODBCConfigurationError") from exc
    except ValueError as exc:
        raise ApiError(str(exc), 400, "ValueError") from exc
    except pyodbc.Error as exc:
        raise ApiError(_pyodbc_message(exc), 400, "pyodbc.Error") from exc


def _pyodbc_message(exc: BaseException) -> str:
    args = [str(a).replace("\x00", "") for a in exc.args]
    return " ".join(args)[:600]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def connection_policy() -> dict[str, list[str]]:
    """What this deployment approves, for the page to show; the connector is what enforces it."""

    def listed(name: str, separators: str) -> list[str]:
        return [item.strip() for item in re.split(f"[{re.escape(separators)}]", os.environ.get(name, "")) if item.strip()]

    return {
        "allowedDrivers": listed("ODBC_ALLOWED_DRIVERS", ","),
        "filedsnDirs": listed("ODBC_FILEDSN_DIRS", "," + os.pathsep),
        "dsnAttributes": listed("ODBC_DSN_ATTRIBUTES", ","),
    }


# SQLGlot's dialects by the products that speak them. The first group is what the connector infers from
# an engine's name; a dialect SQLGlot adds later still appears, under its own name.
_INFERRED_DIALECTS = {
    "bigquery": "BigQuery", "clickhouse": "ClickHouse", "databricks": "Databricks", "doris": "Apache Doris", "dremio": "Dremio",
    "duckdb": "DuckDB", "exasol": "Exasol", "hive": "Apache Hive", "mysql": "MySQL, MariaDB", "oracle": "Oracle",
    "postgres": "PostgreSQL", "presto": "Presto", "redshift": "Amazon Redshift", "singlestore": "SingleStore",
    "snowflake": "Snowflake", "spark": "Apache Spark", "sqlite": "SQLite", "starrocks": "StarRocks", "teradata": "Teradata",
    "trino": "Trino", "tsql": "SQL Server, Sybase, Virtuoso",
}
_OTHER_DIALECTS = {
    "athena": "Amazon Athena", "drill": "Apache Drill", "druid": "Apache Druid", "dune": "Dune", "fabric": "Microsoft Fabric",
    "materialize": "Materialize", "risingwave": "RisingWave", "spark2": "Apache Spark 2",
}
_NOT_SQL = {"", "dax", "prql", "solr", "tableau"}


def dialects() -> list[dict[str, Any]]:
    """The dialects the installed SQLGlot has, for the override list."""
    installed = {name.lower() for name in sqlglot.dialects.DIALECTS} - _NOT_SQL
    labels = _INFERRED_DIALECTS | _OTHER_DIALECTS
    return sorted(({"name": n, "label": labels.get(n, n), "inferred": n in _INFERRED_DIALECTS} for n in installed), key=lambda d: d["label"].casefold())


def api_env(_: dict[str, Any]) -> dict[str, Any]:
    dsns = dsn_catalog()
    default = next((d["name"] for d in dsns if d["name"].casefold() == "localvirtuoso"), dsns[0]["name"] if dsns else "")
    return {
        "driverManager": driver_manager(),
        "dsns": dsns,
        "drivers": sorted(set(pyodbc.drivers())),
        "policy": connection_policy(),
        "dialects": dialects(),
        "storedCredential": stored_credential_available(),
        "defaults": {
            "kind": "dsn",
            "dsn": default,
            "user": "dba",
            "useStored": True,
            "timeout": 5,
            "limit": 50,
            "attributes": "",
        },
    }


def api_catalogs(body: dict[str, Any]) -> dict[str, Any]:
    db, _ = build_connector(body["form"], catalog=None, schemas=None, label="catalog-probe")
    try:
        return {"catalogs": sorted(db._catalog_names(), key=str.casefold), "dbms": db.dbms_name, "default": db._bound_catalog}
    finally:
        db.close()


def _name(value: Any) -> str:
    """A catalog identifier without the blanks some drivers pad it with."""
    return str(value if value is not None else "").rstrip(" ")


def _listed(db: Any, function: str, schema: str | None, literal: tuple[str, ...] = (), **names: str) -> list[Any]:
    """Rows of one ODBC catalog call, for one schema of the connector's catalog (None: its tables without a schema).

    The names are search patterns, so they are escaped. A driver that takes them literally finds nothing that
    way and is asked again with the names as they are. *literal* names arguments that are never patterns.
    """
    given = {**({"catalog": db._catalog} if db._catalog else {}), **({"schema": schema} if schema else {}), **names}
    escaped = {key: value if key in literal else db._pattern(value) for key, value in given.items()}

    def rows(arguments: dict[str, str]) -> list[Any]:
        return [r for r in db._catalog_rows(function, **arguments) if db._in_scope(r[0]) and _name(r[1]) == (schema or "")]

    found = rows(escaped)
    return found if found or escaped == given else rows(given)


def _driver_call(call: Any) -> Any:
    try:
        return call()
    except pyodbc.Error as exc:
        raise ApiError(_pyodbc_message(exc), 400, "pyodbc.Error") from exc


def api_open(body: dict[str, Any]) -> dict[str, Any]:
    """Connect for browsing: the catalogs, and nothing below them yet."""
    form = body["form"]
    catalog = (body.get("catalog") or "").strip()
    with NAV.lock, SESSION.lock:
        db, url = build_connector(form, catalog=catalog or None, schemas=None, label="lookup")
        try:
            names = sorted(set(db._catalog_names()), key=str.casefold)
        except pyodbc.Error as exc:
            db.close()
            raise ApiError(_pyodbc_message(exc), 400, "pyodbc.Error") from exc
        except jobs.Cancelled:
            db.close()
            raise
        SESSION.close()
        NAV.close()
        home = next((n for n in names if n.casefold() == db._catalog.casefold()), db._catalog)
        if home and home not in names:
            names.insert(0, home)
        NAV.form, NAV.home, NAV.default, NAV.dbs = dict(form), home, "" if catalog else home, {home: db}
        return {"url": url, "dbms": db.dbms_name.strip(), "dialect": db.dialect, "catalogs": names, "selectable": True, "home": home,
                "user": _name(db._getinfo(47))}  # SQL_USER_NAME


ANY = "%"  # ODBC's search pattern for "all"


def api_schemas(body: dict[str, Any]) -> dict[str, Any]:
    """The schemas of one catalog, or of all of them for ``%``."""
    catalog = body.get("catalog") or ""
    with NAV.lock:
        db = NAV.db(NAV.home if catalog == ANY else catalog)
        if not catalog:
            # No catalogs (Oracle): ask for the schema names alone (SQL_ALL_SCHEMAS), which is quick on a large database.
            rows = _driver_call(lambda: db._catalog_rows("tables", probe=True, catalog="", schema=ANY, table=""))
        else:
            # That call is not limited to a catalog, so a catalog's schemas are those its tables and views are in.
            rows = _driver_call(lambda: _matching(db, "tables", catalog, ANY))
    names = {_name(r[1]) for r in rows}
    return {"schemas": sorted(names - {""}, key=str.casefold), "none": "" in names}


def _matching(db: Any, function: str, catalog: str, schema: str) -> list[Any]:
    """Rows of a catalog call for a catalog and schema, either of which may be ``%``; schema "" is objects with none."""
    if catalog != ANY and schema != ANY:
        return _listed(db, function, schema or None)
    names = {} if not catalog else {"catalog": ANY if catalog == ANY else db._pattern(catalog)}
    if schema:
        names["schema"] = ANY if schema == ANY else db._pattern(schema)
    # The object is given as % too: a driver may read a lone catalog % as a request for the catalogs' names.
    rows = db._catalog_rows(function, **names, **{"tables": {"table": ANY}, "procedures": {"procedure": ANY}}[function])
    return [r for r in rows if (catalog == ANY or db._in_scope(r[0])) and (schema == ANY or _name(r[1]) == schema)]


def api_objects(body: dict[str, Any]) -> dict[str, Any]:
    """Tables and views, or procedures, within a catalog and schema. Procedures are apart: there can be thousands."""
    catalog, schema = body.get("catalog") or "", body.get("schema") or ""
    with NAV.lock:
        db = NAV.db(NAV.home if catalog == ANY else catalog)
        rows = _driver_call(lambda: _matching(db, "procedures" if body.get("procedures") else "tables", catalog, schema))

    def listed(chosen: Any) -> list[dict[str, str]]:
        # One entry per name: an overloaded routine comes once per signature.
        unique = {(_name(r[0]) or (catalog if catalog != ANY else ""), _name(r[1]), _name(r[2])) for r in chosen}
        return [dict(zip(("catalog", "schema", "name"), key)) for key in sorted(unique, key=lambda k: (k[2].casefold(), k))]

    if body.get("procedures"):
        return {"procedures": listed(rows)}
    shown = [r for r in rows if _name(r[3]).upper() not in ("SYSTEM TABLE", "SYSTEM VIEW", "SYNONYM", "ALIAS")]
    return {
        "tables": listed(r for r in shown if db._table_type(r[3]) == "base table"),
        "views": listed(r for r in shown if db._table_type(r[3]) != "base table"),
        "hidden": len(rows) - len(shown),
    }


def _part(call: Any) -> dict[str, Any]:
    """One tab's rows, or why the driver could not give them, so one failed call does not hide the others."""
    try:
        return {"rows": call()}
    except pyodbc.Error as exc:
        return {"rows": [], "error": _pyodbc_message(exc)}


def _cell(row: Any, index: int) -> Any:
    value = jsonable(row[index]) if len(row) > index else None
    return value.rstrip(" ") if isinstance(value, str) else value


def api_object(body: dict[str, Any]) -> dict[str, Any]:
    """One table or view: structure and keys, each straight from its ODBC catalog call."""
    schema, name = body.get("schema") or None, body["name"]
    with NAV.lock:
        db = NAV.db(body.get("catalog") or "")
        scope = db._catalog_args()

        def columns() -> list[dict[str, Any]]:
            rows = [r for r in _listed(db, "columns", schema, ("catalog",), table=name) if _name(r[2]) == name]
            nullable = {0: "NOT NULL", 1: "yes"}
            return [{"#": _cell(r, 16), "Column": _cell(r, 3), "Type": _cell(r, 5), "Size": _cell(r, 6), "Scale": _cell(r, 8),
                     "Null": nullable.get(_cell(r, 10), "?"), "Default": _cell(r, 12), "Remarks": _cell(r, 11)} for r in rows]

        def primary() -> list[dict[str, Any]]:
            rows = db._catalog_rows("primaryKeys", table=name, schema=schema, **scope)
            return [{"#": _cell(r, 4), "Column": _cell(r, 3), "Key": _cell(r, 5)} for r in rows if db._in_scope(r[0])]

        def dotted(row: Any, start: int) -> str:
            return ".".join(str(part) for part in (_cell(row, i) for i in range(start, start + 4)) if part)

        def outgoing() -> list[dict[str, Any]]:
            catalog = {"foreignCatalog": db._catalog} if db._catalog else {}
            rows = db._catalog_rows("foreignKeys", foreignTable=name, foreignSchema=schema, **catalog)
            return [{"#": _cell(r, 8), "Column": _cell(r, 7), "References": dotted(r, 0), "Key": _cell(r, 11)} for r in rows]

        def incoming() -> list[dict[str, Any]]:
            rows = db._catalog_rows("foreignKeys", table=name, schema=schema, **scope)
            return [{"Referenced by": dotted(r, 4), "Column": _cell(r, 3), "Key": _cell(r, 11)} for r in rows]

        qualified = db.qualify(schema, name)
        return {"qualified": qualified, "sampleSql": limited_select(db.dialect, qualified, 10), "structure": _part(columns),
                "primaryKeys": _part(primary), "foreignKeys": _part(outgoing), "referencedBy": _part(incoming)}


JOIN_CAP = 20  # tables; each costs a catalog call


def api_join(body: dict[str, Any]) -> dict[str, Any]:
    """A query for each group of the chosen tables that foreign keys link, and the names of those with no link."""
    chosen = [(t.get("schema") or "", t["name"]) for t in body.get("tables") or []]
    wanted = chosen[:JOIN_CAP]
    with NAV.lock:
        db = NAV.db(body.get("catalog") or "")
        edges: list[tuple[tuple[str, str], tuple[str, str], list[tuple[str, str]]]] = []  # child, parent, (child, parent) columns
        for schema, name in wanted:
            catalog = {"foreignCatalog": db._catalog} if db._catalog else {}
            try:
                rows = db._catalog_rows("foreignKeys", foreignTable=name, foreignSchema=schema or None, **catalog)
            except pyodbc.Error:
                continue  # a driver without foreign keys, or an object that has none: nothing to join on
            keys: list[tuple[Any, list[tuple[str, str]]]] = []
            for r in rows:
                parent, label = (_name(r[1]), _name(r[2])), (_name(r[1]), _name(r[2]), _cell(r, 11))
                if parent not in wanted or parent == (schema, name) or not db._in_scope(r[0]):
                    continue
                if not keys or keys[-1][0] != label or _cell(r, 8) == 1:
                    keys.append((label, []))
                keys[-1][1].append((_name(r[7]), _name(r[3])))
            edges += [((schema, name), label[:2], pairs) for label, pairs in keys]

        def reach(start: tuple[str, str], free: list[tuple[str, str]]) -> list[tuple[tuple[str, str], list[str]]]:
            """*start* and the tables it refers to, directly or through others, each with its join condition.

            Never the other way, to tables that refer to one here: two of those would multiply each other's rows.
            """
            joined = {start: []}
            while True:
                step = next(((c, p, on) for c, p, on in edges if c in joined and p in free and p not in joined), None)
                if step is None:
                    return list(joined.items())
                child, parent, pairs = step
                q = db._quote_name
                joined[parent] = [f"{q(alias[child])}.{q(a)} = {q(alias[parent])}.{q(b)}" for a, b in pairs]

        alias: dict[tuple[str, str], str] = {}
        for table in wanted:
            alias[table] = table[1] if table[1] not in alias.values() else f"{table[1]}_{len(alias) + 1}"
        def query(group: list[tuple[tuple[str, str], list[str]]]) -> str:
            q, columns = db._quote_name, {}
            for (schema, name), _ in group:
                columns[(schema, name)] = [_name(r[3]) for r in _listed(db, "columns", schema or None, ("catalog",), table=name) if _name(r[2]) == name]
            seen = [c.casefold() for names in columns.values() for c in names]
            # A name that several tables have is given its table's, so that the headings tell them apart.
            lines = [", ".join(f"{q(alias[t])}.{q(c)}" + (f" AS {q(alias[t] + '_' + c)}" if seen.count(c.casefold()) > 1 else "") for c in names) or f"{q(alias[t])}.*"
                     for t, names in columns.items()]
            named = [f"{db.qualify(t[0] or None, t[1])} {q(alias[t])}" for t, _ in group]
            source = named[0] + "".join(f"\n  LEFT JOIN {n} ON {' AND '.join(on)}" for n, (_, on) in zip(named[1:], group[1:]))
            return limited_select(db.dialect, "\n" + source, 10, "\n  " + ",\n  ".join(lines)).replace(" FROM \n", "\nFROM ")

        free, joins = list(wanted), []
        while True:
            best = max((reach(t, free) for t in free), key=len, default=[])
            if len(best) < 2:
                break
            joins.append({"sql": _driver_call(lambda: query(best)), "tables": [t[1] for t, _ in best]})
            free = [t for t in free if t not in dict(best)]
        return {"joins": joins, "alone": [t[1] for t in free], "notLookedAt": len(chosen) - len(wanted)}


def api_definition(body: dict[str, Any]) -> dict[str, Any]:
    """A view's text, where the engine has the standard information_schema.views; ODBC has no call for it."""
    quoted = {k: (body.get(k) or "").replace("'", "''") for k in ("schema", "name")}
    where = f" WHERE table_name = '{quoted['name']}'" + (f" AND table_schema = '{quoted['schema']}'" if quoted["schema"] else "")
    with NAV.lock:
        db = NAV.db(body.get("catalog") or "")
        prefixes = [f"{db._quote_name(db._catalog)}."] if db._catalog and db._catalog_in_names else []
        for prefix in [*prefixes, ""]:
            try:
                if "postgres" in (db.dbms_name or "").casefold():
                    every = sources.postgres_views(db, 15)
                    frame = every[(every["table_name"] == body.get("name")) & (every["table_schema"] == (body.get("schema") or "public"))][["view_definition"]]
                else:
                    frame = db.execute(f"SELECT view_definition FROM {prefix}information_schema.views{where}", timeout_s=5)
            except (pyodbc.Error, StatementTimeout):
                continue
            if len(frame) and frame.iloc[0, 0]:
                return {"definition": str(frame.iloc[0, 0])}
    return {"definition": None}


def api_procedure(body: dict[str, Any]) -> dict[str, Any]:
    """A procedure's parameters, from SQLProcedureColumns."""
    name = body["name"]
    kinds = {1: "in", 2: "in/out", 3: "result column", 4: "out", 5: "returns"}
    with NAV.lock:
        db = NAV.db(body.get("catalog") or "")

        def parameters() -> list[dict[str, Any]]:
            rows = _listed(db, "procedureColumns", body.get("schema") or None, ("catalog",), procedure=name)
            return [{"Parameter": _cell(r, 3), "Direction": kinds.get(_cell(r, 4), "?"), "Type": _cell(r, 6), "Size": _cell(r, 7)}
                    for r in rows if _name(r[2]) == name]

        return {"parameters": _part(parameters)}


def api_connect(body: dict[str, Any]) -> dict[str, Any]:
    form = NAV.form if body.get("fromLookup") else body["form"]
    if not form:
        raise ApiError("Connect first.", 409, "NotConnected")
    catalog = (body.get("catalog") or "").strip() or None
    schemas = [s for s in body.get("schemas") or [] if s]
    label = f"{(form.get('dsn') or form.get('filedsn') or form.get('driver') or 'odbc')}-{catalog or 'default'}"
    with SESSION.lock:
        SESSION.close()
        # A connection opens in its default catalog. Some drivers (SQLite) refuse to be told to switch to it.
        already_there = body.get("fromLookup") and catalog == NAV.default
        db, url = build_connector(form, catalog=None if already_there else catalog, schemas=schemas, label=label)
        try:
            # Listing every schema reads the whole catalog, which a large one (Oracle's) may never finish,
            # so when the user has named the schemas those are the ones offered.
            available = schemas if schemas and body.get("schemasNamed") else db.get_schemas()
            started = time.monotonic()
            data = extract_tabular_db_data(db)  # the ingestion pipeline's first stage
            elapsed = time.monotonic() - started
        except ValueError as exc:
            db.close()
            raise ApiError(str(exc), 400, "ValueError") from exc
        except Exception as exc:  # noqa: BLE001
            db.close()
            raise ApiError(_pyodbc_message(exc) if isinstance(exc, pyodbc.Error) else str(exc), 400, type(exc).__name__) from exc
        except jobs.Cancelled:
            db.close()
            raise
        SESSION.db, SESSION.full, SESSION.data, SESSION.extract_seconds = db, data, data, elapsed
        SESSION.form = dict(form)
        tables = data["tables"]
        SESSION.meta = {"url": url, "catalog": catalog, "schemas": schemas, "available": available}
        return {
            "url": url,
            "dbms": db.dbms_name,
            "dialect": db.dialect,
            "databaseName": db.database_name,
            "catalog": catalog or db._bound_catalog,
            "schemasAvailable": available,
            "schemasSelected": schemas,
            "textCastType": db.text_cast_type,
            "counts": _counts(data),
            "extractSeconds": round(elapsed, 2),
            "sampleSql": suggested_sql(db, tables),
        }


def _counts(data: dict[str, Any]) -> dict[str, int]:
    tables = data["tables"]
    base = int((tables["table_type"] == "base table").sum()) if len(tables) else 0
    return {"tables": base, "views": len(tables) - base, "columns": len(data["columns"]), "pks": len(data["pks"]), "fks": len(data["fks"])}


def _need_session() -> Session:
    if SESSION.db is None:
        raise ApiError("Connect first.", 409, "NotConnected")
    return SESSION


KEY_CHECK_S = 10


def _check_key(s: Session, table: selection.Name, key: list[str]) -> dict[str, str]:
    """Whether *key* tells the rows of *table* apart, asked of the rows themselves."""
    q = s.db._quote.strip()
    names = [q + c.replace(q, q * 2) + q if q else c for c in key]
    listed, of = ", ".join(names), s.db.qualify(table[0] or None, table[1])
    try:
        twice = f"{of} WHERE {' AND '.join(f'{n} IS NOT NULL' for n in names)} GROUP BY {listed} HAVING COUNT(*) > 1"
        if len(s.db.execute(limited_select(s.db.dialect, twice, 1, listed), timeout_s=KEY_CHECK_S)):
            return {"status": "duplicates", "detail": "Some rows have the same values here, so they would become one thing. Add a column that tells them apart."}
        empty = f"{of} WHERE {' OR '.join(f'{n} IS NULL' for n in names)}"
        if len(s.db.execute(limited_select(s.db.dialect, empty, 1, listed), timeout_s=KEY_CHECK_S)):
            return {"status": "nulls", "detail": "Unique, but some rows have no value here. Those rows are left out."}
    except StatementTimeout:
        return {"status": "unknown", "detail": f"Not checked: it took more than {KEY_CHECK_S} seconds. Rows with the same values here become one thing."}
    except pyodbc.Error as exc:
        return {"status": "error", "detail": "These columns cannot identify rows: " + _pyodbc_message(exc)}
    return {"status": "unique", "detail": "Different in every row."}


def api_select(body: dict[str, Any]) -> dict[str, Any]:
    """The selection. With ``tables`` ([] for all) and ``keys``, after making it what they say."""
    s = _need_session()
    dropped: list[str] = []
    if "tables" in body:
        try:
            picked = {selection.find(s.full, t.get("schema") or "", t["name"]) for t in body["tables"]}
            keys = {selection.find(s.full, k.get("schema") or "", k["name"]): list(dict.fromkeys(k["columns"])) for k in body.get("keys") or [] if k.get("columns")}
            for table, key in keys.items():
                selection.check_key(s.full, table, key)
        except selection.SelectionError as exc:
            raise ApiError(str(exc), 400, "SelectionError") from exc
        for table, key in keys.items():
            if (table, *key) not in s.key_checks:
                s.key_checks[(table, *key)] = _check_key(s, table, key)
        good = {t: k for t, k in keys.items() if s.key_checks[(t, *k)]["status"] not in ("duplicates", "error")}
        s.picked, s.keys = picked, keys
        s.data = selection.apply(s.full, picked, good)
        links = s.cache.get("links") or []
        s.cache = {k: v for k, v in s.cache.items() if k in ("base", "infer", "edits", "splits", "left")}
        if links:
            still = {t["term"] for t in ontologies.targets(_maps(s))}
            s.cache["links"] = [x for x in links if x.own in still]
            dropped = [x.own for x in links if x.own not in still]
    return {
        "all": not s.picked, "of": len(s.full["tables"]), "picked": [{"schema": t[0], "name": t[1]} for t in sorted(s.picked)],
        "counts": _counts(s.data), "leftOut": selection.left_out(s.full, s.picked), "dropped": dropped,
        "keyless": [{**k, "key": (key := s.keys.get((k["schema"], k["name"]), [])), "check": s.key_checks.get(((k["schema"], k["name"]), *key))}
                    for k in selection.keyless(s.full, s.picked)],
    }


def limited_select(dialect: str, qualified: str, n: int, columns: str = "*") -> str:
    if dialect in ("tsql", "fabric"):
        return f"SELECT TOP {n} {columns} FROM {qualified}"
    if dialect == "oracle":
        return f"SELECT {columns} FROM {qualified} FETCH FIRST {n} ROWS ONLY"
    return f"SELECT {columns} FROM {qualified} LIMIT {n}"


def suggested_sql(db: Any, tables: pd.DataFrame) -> str:
    base = tables[tables["table_type"] == "base table"] if len(tables) else tables
    if not len(base):
        return "SELECT 1"
    row = base.iloc[0]
    return limited_select(db.dialect, db.qualify(row["table_schema"], row["table_name"]), 5)


def api_tables(_: dict[str, Any]) -> dict[str, Any]:
    s = _need_session()
    d = s.data
    cols = d["columns"].groupby(["table_schema", "table_name"]).size().to_dict()
    pks: dict[tuple[str, str], list[str]] = {}
    for r in d["pks"].itertuples(index=False):
        pks.setdefault((r.table_schema, r.table_name), []).append(r.column_name)
    fks: dict[tuple[str, str], int] = {}
    for r in d["fks"].itertuples(index=False):
        fks[(r.table_schema, r.table_name)] = fks.get((r.table_schema, r.table_name), 0) + 1
    out = [
        {
            "schema": r.table_schema,
            "name": r.table_name,
            "type": r.table_type,
            "columns": int(cols.get((r.table_schema, r.table_name), 0)),
            "pk": pks.get((r.table_schema, r.table_name), []),
            "fks": fks.get((r.table_schema, r.table_name), 0),
        }
        for r in d["tables"].itertuples(index=False)
    ]
    return {"tables": out}


def api_table(body: dict[str, Any]) -> dict[str, Any]:
    s = _need_session()
    schema, name = body["schema"], body["name"]
    d = s.data
    match = (d["columns"]["table_schema"] == schema) & (d["columns"]["table_name"] == name)
    columns = d["columns"][match].sort_values("ordinal_position")
    pk = {r.column_name for r in d["pks"].itertuples(index=False) if r.table_schema == schema and r.table_name == name}
    fk_out = [r for r in d["fks"].itertuples(index=False) if r.table_schema == schema and r.table_name == name]
    fk_in = [r for r in d["fks"].itertuples(index=False) if r.referenced_schema == schema and r.referenced_table == name]
    view = d["views"][(d["views"]["table_schema"] == schema) & (d["views"]["table_name"] == name)]
    qualified = s.db.qualify(schema, name)
    return {
        "schema": schema,
        "name": name,
        "qualified": qualified,
        "columns": [
            {
                "name": r.column_name,
                "type": r.data_type,
                "nullable": jsonable(r.is_nullable),
                "pk": r.column_name in pk,
                "fk": next(
                    (f"{f.referenced_schema}.{f.referenced_table}.{f.referenced_column}" for f in fk_out if f.column_name == r.column_name),
                    None,
                ),
            }
            for r in columns.itertuples(index=False)
        ],
        "referencedBy": [f"{f.table_schema}.{f.table_name}.{f.column_name}" for f in fk_in],
        "viewDefinition": jsonable(view.iloc[0]["view_definition"]) if len(view) else None,
        "sampleSql": limited_select(s.db.dialect, qualified, 10),
    }


_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|create|alter|truncate|grant|revoke|merge|call|exec|execute|replace)\b", re.I
)


def is_read_only(sql: str, dialect: str) -> tuple[bool, str]:
    """Accept one SELECT-shaped statement. Advisory: the engine is not asked to enforce it."""
    text = sql.strip().rstrip(";").strip()
    if not text:
        return False, "Enter a statement."
    try:
        trees = [t for t in sqlglot.parse(text, read=dialect) if t is not None]
        if len(trees) != 1:
            return False, "Run one statement at a time."
        tree = trees[0]
        if not isinstance(tree, exp.Query):
            return False, "Only SELECT statements are allowed in this demo."
        banned = (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Alter, exp.Command)
        if tree.find(*banned):
            return False, "Only SELECT statements are allowed in this demo."
        return True, ""
    except sqlglot.errors.SqlglotError:
        # Engine-specific syntax sqlglot cannot parse: fall back to a conservative check.
        if ";" in text or not re.match(r"(?is)^\s*(select|with)\b", text) or _FORBIDDEN.search(text):
            return False, "Could not verify that this is a read-only SELECT."
        return True, ""


def _sql_connector() -> Any:
    """What the SQL box runs on: the lookups' first connection, else the one ingestion read from."""
    return NAV.dbs.get(NAV.home) or _need_session().db


def api_query(body: dict[str, Any]) -> dict[str, Any]:
    db = _sql_connector()
    sql = (body.get("sql") or "").strip().rstrip(";")
    timeout = max(1.0, min(float(body.get("timeout") or 5), 120.0))
    limit = max(1, min(int(body.get("limit") or 50), ROW_CAP))
    ok, why = is_read_only(sql, db.dialect)
    if not ok:
        raise ApiError(why, 400, "NotReadOnly")
    started = time.monotonic()
    try:
        frame = db.execute(sql, timeout_s=timeout)
    except StatementTimeout:
        return {
            "error": f"Stopped by the {timeout:g}s statement timeout. Raise Timeout and run it again, or simplify the query.",
            "kind": "StatementTimeout",
            "elapsedMs": round((time.monotonic() - started) * 1000),
        }
    except pyodbc.Error as exc:
        return {"error": _pyodbc_message(exc), "kind": "pyodbc.Error", "sqlstate": str(exc.args[0]) if exc.args else None,
                "elapsedMs": round((time.monotonic() - started) * 1000)}
    result = frame_rows(frame, limit)
    result.update({"elapsedMs": round((time.monotonic() - started) * 1000), "sql": sql})
    return result


def api_extract(_: dict[str, Any]) -> dict[str, Any]:
    s = _need_session()
    parts = {}
    for key in ("tables", "columns", "views", "pks", "fks", "queries"):
        frame = s.data.get(key)
        if frame is None:
            continue
        parts[key] = {"shape": [int(frame.shape[0]), int(frame.shape[1])], **frame_rows(frame, ROW_CAP)}
    return {
        "databaseName": s.data.get("database_name"),
        "seconds": round(s.extract_seconds, 2),
        "parts": parts,
        "stages": [
            {"name": "Connect through ODBC", "status": "done", "detail": f"{s.db.dbms_name}, dialect {s.db.dialect}"},
            {"name": "Extract catalog (extract_tabular_db_data)", "status": "done",
             "detail": f"{len(s.data['tables'])} tables and views, {len(s.data['columns'])} columns, {len(s.data['fks'])} foreign keys in {s.extract_seconds:.1f}s"},
            {"name": "Write catalog to a relational and vector store", "status": "not run", "detail": "needs a DBMS that holds tables and vector indexes"},
            {"name": "Embed tables and columns", "status": "not run", "detail": "needs an embedding model: an endpoint, or one the DBMS runs itself"},
            {"name": "Compile the semantic layer", "status": "not run", "detail": "needs reasoning and embedding model endpoints"},
        ],
    }


# --- draft ontology -------------------------------------------------------

_XSD = [
    (("int", "smallint", "bigint", "tinyint", "serial"), "xsd:integer"),
    (("decimal", "numeric", "money"), "xsd:decimal"),
    (("float", "real", "double"), "xsd:double"),
    (("bit", "bool"), "xsd:boolean"),
    (("datetime", "timestamp"), "xsd:dateTime"),
    (("date",), "xsd:date"),
    (("time",), "xsd:time"),
    (("binary", "blob", "image"), "xsd:hexBinary"),
]


def xsd_type(sql_type: str) -> str:
    t = (sql_type or "").casefold()
    for needles, xsd in _XSD:
        if any(t.startswith(n) or n in t.split() for n in needles):
            return xsd
    return "xsd:string"


def _local(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name)
    return cleaned if re.match(r"[A-Za-z_]", cleaned) else "_" + cleaned


def _lit(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _sketch_names(data: dict[str, Any]) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str, str], str]]:
    """The class of each table and the property of each column, as the sketch names them."""
    tables = data["tables"]
    name_counts = tables["table_name"].value_counts().to_dict() if len(tables) else {}
    cls = {
        (r.table_schema, r.table_name): _local(r.table_name if name_counts[r.table_name] == 1 else f"{r.table_schema}_{r.table_name}")
        for r in tables.itertuples(index=False)
    }
    prop = {
        (c.table_schema, c.table_name, c.column_name): f"{cls[(c.table_schema, c.table_name)]}_{_local(c.column_name)}"
        for c in data["columns"].itertuples(index=False)
        if (c.table_schema, c.table_name) in cls
    }
    return cls, prop


def draft_ontology(db: Any, data: dict[str, Any], catalog: str | None, base: str) -> str:
    tables, columns, pks, fks = data["tables"], data["columns"], data["pks"], data["fks"]
    cls, prop = _sketch_names(data)
    fk_cols = {(f.table_schema, f.table_name, f.column_name): f for f in fks.itertuples(index=False)}
    where = f"{db.database_name}" + (f" (catalog {catalog})" if catalog else "")
    out = [
        f"@prefix : <{base}ontology#> .",
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
        "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .",
        "",
        f"<{base}ontology> a owl:Ontology ;",
        f"    rdfs:label {_lit('Draft ontology of ' + where)}@en ;",
        '    rdfs:comment "A deterministic sketch from the ODBC catalog: tables become classes, columns datatype properties, foreign keys object properties, primary keys owl:hasKey. It is not the LLM-compiled Auto-Ontology semantic layer."@en .',
        "",
    ]
    for t in tables.itertuples(index=False):
        c = cls[(t.table_schema, t.table_name)]
        kind = "view" if t.table_type != "base table" else "table"
        out += [f":{c} a owl:Class ;", f"    rdfs:label {_lit(t.table_name)}@en ;", f"    rdfs:comment {_lit(f'{kind} {t.table_schema}.{t.table_name}')}@en"]
        keys = pks[(pks["table_schema"] == t.table_schema) & (pks["table_name"] == t.table_name)].sort_values("ordinal_position")
        if len(keys):
            out[-1] += " ;"
            names = " ".join(f":{prop[(t.table_schema, t.table_name, k)]}" for k in keys["column_name"] if (t.table_schema, t.table_name, k) in prop)
            out.append(f"    owl:hasKey ( {names} ) .")
        else:
            out[-1] += " ."
        out.append("")
    for col in columns.itertuples(index=False):
        key = (col.table_schema, col.table_name, col.column_name)
        if key not in prop:
            continue
        domain = cls[(col.table_schema, col.table_name)]
        note = f"column {col.table_schema}.{col.table_name}.{col.column_name} {col.data_type}" + ("" if col.is_nullable is not False else " NOT NULL")
        if key in fk_cols:
            f = fk_cols[key]
            target = cls.get((f.referenced_schema, f.referenced_table))
            if target:
                out += [f":{prop[key]} a owl:ObjectProperty ;", f"    rdfs:domain :{domain} ; rdfs:range :{target} ;",
                        f"    rdfs:label {_lit(col.column_name)}@en ;",
                        f"    rdfs:comment {_lit(f'foreign key {note} -> {f.referenced_schema}.{f.referenced_table}.{f.referenced_column}')}@en .", ""]
                continue
        out += [f":{prop[key]} a owl:DatatypeProperty ;", f"    rdfs:domain :{domain} ; rdfs:range {xsd_type(col.data_type)} ;",
                f"    rdfs:label {_lit(col.column_name)}@en ;", f"    rdfs:comment {_lit(note)}@en .", ""]
    return "\n".join(out)


# --- Ossie ontology: built by Apache Ossie's own Auto-Ontology converter ---------------------------


def _plain_type(sql_type: Any) -> Any:
    """A column type without the words that say how its values are made, which hide it from the Ossie converter.

    SQL Server's driver reports a key as ``int identity`` and Informix's as ``serial``; both are integers.
    """
    text = re.sub(r"(?i)\s+(identity|auto_increment|unsigned)\b", "", str(sql_type or "")).strip()
    return {"serial": "integer", "serial8": "bigint", "bigserial": "bigint"}.get(text.casefold(), text)


def native_document(db: Any, data: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """An Auto-Ontology model document (the shape its exporter writes) from the ODBC catalog.

    Auto-Ontology builds the semantic layer with an LLM. Without one, every table gets the
    placeholder term Auto-Ontology itself stores when its model cannot name a term: named by
    ``to_term_name(table)``, described "Business entity represented by table <name>", every
    column an attribute, ``generation_status: fallback``.
    """
    dbid = db.database_name
    tid = lambda sch, tbl: f"{dbid}.{sch}.{tbl}"  # noqa: E731
    cid = lambda sch, tbl, col: f"{dbid}.{sch}.{tbl}.{col}"  # noqa: E731
    tables: dict[tuple[str, str], dict[str, Any]] = {}
    for t in data["tables"].itertuples(index=False):
        tables[(t.table_schema, t.table_name)] = {
            "id": tid(t.table_schema, t.table_name), "name": t.table_name, "description": "", "pk": [],
            "type": t.table_type, "columns": [],
        }
    for c in data["columns"].sort_values(["table_schema", "table_name", "ordinal_position"]).itertuples(index=False):
        tables[(c.table_schema, c.table_name)]["columns"].append({
            "id": cid(c.table_schema, c.table_name, c.column_name), "name": c.column_name, "description": "",
            "type": _plain_type(c.data_type), "sample_values": [], "is_nullable": c.is_nullable is not False, "is_unique": False,
        })
    for k in data["pks"].sort_values("ordinal_position").itertuples(index=False):
        tables[(k.table_schema, k.table_name)]["pk"].append(k.column_name)  # Auto-Ontology stores key column names
    for tab in tables.values():  # a single-column primary key is unique, as the catalog records it
        if len(tab["pk"]) == 1:
            for col in tab["columns"]:
                col["is_unique"] = col["name"] == tab["pk"][0]

    fk_sources = {(f.table_schema, f.table_name, f.column_name) for f in data["fks"].itertuples(index=False)}
    excluded = [
        {"table": f"{sch}.{tbl}", "reason": "its primary key includes a foreign-key column, so it is identified through a link"}
        for (sch, tbl), tab in tables.items() if any((sch, tbl, c) in fk_sources for c in tab["pk"])
    ]
    skip_ids = {tid(*e["table"].split(".", 1)) for e in excluded}

    schemas: dict[str, list[dict[str, Any]]] = {}
    for (sch, _), tab in tables.items():
        schemas.setdefault(sch, []).append(tab)
    foreign_keys = [
        {"source_column_id": cid(f.table_schema, f.table_name, f.column_name),
         "target_column_id": cid(f.referenced_schema, f.referenced_table, f.referenced_column)}
        for f in data["fks"].itertuples(index=False)
    ]
    terms, attr_of = [], {}
    for (sch, tbl), tab in tables.items():
        if tab["id"] in skip_ids:
            continue
        attrs = []
        for col in tab["columns"]:
            attr_of[col["id"]] = "attr:" + col["id"]
            attrs.append({"id": attr_of[col["id"]], "name": col["name"], "description": "", "column_id": col["id"]})
        terms.append({
            "id": "term:" + tab["id"], "name": to_term_name(tbl), "description": f"Business entity represented by table {tbl}",
            "generation_status": "fallback", "generation_note": "Placeholder term: this demo runs no LLM compilation.",
            "represents": [tab["id"]], "columns_attributes": attrs,
        })
    # Semantic foreign keys are the links Auto-Ontology's compilation infers between attributes, on top of the declared
    # ones. A catalog-only demo has none to offer, and supplying the declared keys as semantic ones makes the Ossie
    # converter add an inverse ManyToOne link per key, which then identifies the "one" side through the "many" side.
    # Declared foreign keys still become the ontology's relationships, through the data layer.
    semantic_fks: list[dict[str, Any]] = []
    doc = {
        "data_layer": {
            "databases": [{"id": dbid, "dialect": db.dialect, "schemas": [
                {"id": f"{dbid}.{sch}", "name": sch, "database_name": dbid, "tables": ts} for sch, ts in schemas.items()]}],
            "foreign_keys": foreign_keys, "joins": [],
        },
        "semantic_layer": {"terms": terms, "semantic_fks": semantic_fks,
                           "sql_attributes": {"manual": [], "table": [], "sql": [], "bridge_table": []}, "custom_analyses": []},
        "zones": [],
    }
    return doc, excluded


def _described(semantic: str, name: str) -> str:
    """The semantic model with a description, which the Ossie converter gives the ontology and the mapping but not this."""
    if "description" in yaml.safe_load(semantic):
        return semantic
    line = yaml.safe_dump({"description": f"Datasets, fields and relationships of the {name} database"}, width=1000, allow_unicode=True)
    return re.sub(r"(?m)^name:.*\n(?:[ \t]+.*\n)*", lambda found: found[0] + line, semantic, count=1)


def ossie_documents(db: Any, data: dict[str, Any]) -> dict[str, Any]:
    doc, excluded = native_document(db, data)
    text = yaml.safe_dump(doc, sort_keys=False)
    name = db.database_name
    ontology, mapping = convert_auto_ontology_to_ossie_ontology(text, model_name=name)
    semantic = _described(convert_auto_ontology_to_ossie(text, model_name=name), name)
    parsed = yaml.safe_load(ontology)
    mapped = yaml.safe_load(mapping)
    concepts = parsed.get("ontology") or []
    return {
        "ontology": ontology, "mapping": mapping, "semanticModel": semantic,
        "ossieVersion": parsed.get("version"),
        "converter": "apache-ossie-nvidia-auto-ontology " + metadata.version("apache-ossie-nvidia-auto-ontology"),
        "concepts": len(concepts),
        "identified": sum(1 for c in concepts if c.get("identify_by")),
        "mapped": len(mapped.get("concept_mappings") or []),
        "terms": len(doc["semantic_layer"]["terms"]),
        "excluded": excluded,
        "limits": [
            "Terms are placeholders named after tables (generation_status: fallback), the way Auto-Ontology stores a term its model could not name. No LLM compilation ran, so there are no model-written names, descriptions or synonyms.",
            "No semantic foreign keys: those are inferred by Auto-Ontology's compilation. Declared foreign keys still become relationships.",
            *([f"No concept for {', '.join(e['table'] for e in excluded)}: the primary key of each includes a foreign-key column, so it is identified through a link, which Apache's converter loops on (for example Order_Details and Orders). Auto-Ontology's semantic layer has its own bridge-table notion (SQL attributes of source bridge_table), which a catalog-only demo does not reproduce."] if excluded else []),
        ],
    }


# --- RDF ontology: translated from the Ossie ontology -------------------------------------------------

_XSD_OF_VALUE_CONCEPT = {
    "String": "xsd:string", "Integer": "xsd:integer", "Decimal": "xsd:decimal", "Float": "xsd:double",
    "Boolean": "xsd:boolean", "Date": "xsd:date", "DateTime": "xsd:dateTime",
}


def ossie_to_owl(ontology_yaml: str, label: str, base: str) -> dict[str, Any]:
    """Translate an Ossie ontology document into an RDF ontology, in OWL terms (Turtle).

    Concepts become classes; a relationship whose role is a value type (String, Integer, ...) becomes a
    datatype property, one whose role is another concept an object property. ManyToOne and OneToOne are
    functional; OneToOne links are also inverse-functional; ``identify_by`` becomes ``owl:hasKey``.
    """
    doc = yaml.safe_load(ontology_yaml)
    components = doc.get("ontology") or []
    out = [
        f"@prefix : <{base}ontology#> .", "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .", "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .", "",
        f"<{base}ontology> a owl:Ontology ;", f"    rdfs:label {_lit('RDF ontology for ' + label)}@en ;",
        f'    rdfs:comment {_lit("Generated from the Ossie ontology " + str(doc.get("name")) + " by a translation in this demo. Not stored in Auto-Ontology.")}@en .',
        "",
    ]
    datatype_props = object_props = 0
    for comp in components:
        cname = _local(comp["concept"])
        out += [f":{cname} a owl:Class ;", f"    rdfs:label {_lit(comp['concept'])}@en"]
        if comp.get("description"):
            out[-1] += f" ;\n    rdfs:comment {_lit(comp['description'])}@en"
        keys = [f":{cname}_{_local(k)}" for k in comp.get("identify_by") or []]
        out[-1] += (f" ;\n    owl:hasKey ( {' '.join(keys)} ) ." if keys else " .")
        out.append("")
        for rel in comp.get("relationships") or []:
            role = (rel.get("roles") or [{}])[0].get("concept", "")
            iri = f"{cname}_{_local(rel['name'])}"
            multiplicity = rel.get("multiplicity", "ManyToOne")
            if role in _XSD_OF_VALUE_CONCEPT:
                kinds, rng = ["owl:DatatypeProperty"], _XSD_OF_VALUE_CONCEPT[role]
                datatype_props += 1
            else:
                kinds, rng = ["owl:ObjectProperty"], f":{_local(role)}"
                object_props += 1
                if multiplicity == "OneToOne":
                    kinds.append("owl:InverseFunctionalProperty")
            if multiplicity in ("ManyToOne", "OneToOne"):
                kinds.append("owl:FunctionalProperty")
            out += [f":{iri} a {', '.join(kinds)} ;", f"    rdfs:domain :{cname} ; rdfs:range {rng} ;", f"    rdfs:label {_lit(rel['name'])}@en"]
            if rel.get("verbalizes"):
                out[-1] += f" ;\n    rdfs:comment {_lit(rel['verbalizes'][0])}@en"
            out[-1] += " ."
            out.append("")
    return {"turtle": "\n".join(out), "classes": len(components), "datatypeProperties": datatype_props, "objectProperties": object_props}


# --- R2RML: the same terms, tied to the tables and columns they came from ----------------------------------


def _foreign_keys(data: dict[str, Any]) -> dict[tuple[str, str, str], tuple[tuple[str, str], list[tuple[str, str]]]]:
    """For each foreign-key column: the table it refers to and the (child, parent) columns to join on.

    The catalog does not say which columns form one key. Those of a table that together cover the whole primary
    key of the table they refer to, each once, are taken as one; any other column joins on its own.
    """
    keys: dict[tuple[str, str], set[str]] = {}
    for k in data["pks"].itertuples(index=False):
        keys.setdefault((k.table_schema, k.table_name), set()).add(k.column_name)
    groups: dict[tuple[tuple[str, str], tuple[str, str]], list[tuple[str, str]]] = {}
    for f in data["fks"].itertuples(index=False):
        pairs = groups.setdefault(((f.table_schema, f.table_name), (f.referenced_schema, f.referenced_table)), [])
        if (f.column_name, f.referenced_column) not in pairs:
            pairs.append((f.column_name, f.referenced_column))
    out = {}
    for (child, parent), pairs in groups.items():
        whole = len(pairs) > 1 and len({p for _, p in pairs}) == len(pairs) and {p for _, p in pairs} == keys.get(parent)
        for pair in pairs:
            out[(*child, pair[0])] = (parent, pairs if whole else [pair])
    return out


def _keys(data: dict[str, Any]) -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = {}
    for k in data["pks"].sort_values("ordinal_position").itertuples(index=False):
        out.setdefault((k.table_schema, k.table_name), []).append(k.column_name)
    return out


def _sql_name(db: Any, table: tuple[str, str]) -> str:
    return r2rml.table_name(db.qualify(table[0] or None, table[1]), db._quote, db._getinfo(28))


def _maps_from_ossie(db: Any, data: dict[str, Any], ossie: dict[str, Any]) -> dict[tuple[str, str], r2rml.ClassMap]:
    """Class maps, by table, for the ontology made from Ossie, read off Ossie's own mapping and semantic model."""
    def same(name: str) -> str:  # WorkOfArt and work_of_art are the same table to Ossie
        return re.sub(r"[^a-z0-9]", "", name.lower())

    prefix = db.database_name + "."
    tables = {f"{prefix}{t.table_schema}.{t.table_name}": (t.table_schema, t.table_name) for t in data["tables"].itertuples(index=False)}
    datasets = {}
    for d in yaml.safe_load(ossie["semanticModel"]).get("datasets") or []:
        if d.get("source") in tables:
            columns = {f["name"]: f["expression"]["nonportable_dialects"][0]["expression"] for f in d.get("fields") or []}
            datasets[same(d["name"])] = (tables[d["source"]], columns)
    # Ossie writes the column behind a relationship as dataset.field, in names of its own.
    where: dict[tuple[str, str], str] = {}
    for mapped in yaml.safe_load(ossie["mapping"]).get("concept_mappings") or []:
        for link in mapped.get("link_mappings") or []:
            for child in link.get("children") or []:
                if "." in str(child.get("object_mapping", {}).get("expression", "")):
                    where[(mapped["concept"], child["relationship"])] = child["object_mapping"]["expression"].split(".", 1)[1]
    keys, foreign, out = _keys(data), _foreign_keys(data), {}
    unplaced: list[tuple[tuple[str, str], str, str]] = []
    for concept in yaml.safe_load(ossie["ontology"]).get("ontology") or []:
        term = _local(concept["concept"])
        if same(concept["concept"]) not in datasets:
            continue
        table, columns = datasets[same(concept["concept"])]
        entry = r2rml.ClassMap(term, _sql_name(db, table), keys.get(table, []))
        for rel in concept.get("relationships") or []:
            role = (rel.get("roles") or [{}])[0].get("concept", "")
            column = columns.get(where.get((concept["concept"], rel["name"]), rel["name"]))
            prop = f"{term}_{_local(rel['name'])}"
            if role in _XSD_OF_VALUE_CONCEPT:
                if column is not None:
                    entry.values.append((prop, column, _XSD_OF_VALUE_CONCEPT[role]))
            elif (*table, column) in foreign:
                entry.links.append((prop, _local(role), foreign[(*table, column)][1]))
            else:
                unplaced.append((table, prop, _local(role)))
        out[table] = entry
    # Ossie's mapping leaves out a link that joins on something other than the primary key it refers to
    # (Artist.CountryCode to Countries.Code). The foreign key itself still says which columns those are.
    for table, prop, target in unplaced:
        joined = {child for _, _, pairs in out[table].links for child, _ in pairs}
        left = [pairs for (*t, column), (parent, pairs) in foreign.items()
                if tuple(t) == table and column not in joined and parent in out and out[parent].term == target]
        if len(left) == 1:
            out[table].links.append((prop, target, left[0]))
    return out


def _snake(name: str) -> str:
    """A column named the way the Ossie converter names one: ShipVia becomes ship_via."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name))
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower() or "column"


def add_tables_ossie_left_out(db: Any, data: dict[str, Any], maps: dict[tuple[str, str], r2rml.ClassMap], excluded: list[dict[str, str]]) -> dict[str, Any]:
    """Classes for the tables the Ossie converter cannot take, those whose primary key includes a foreign key.

    Named by the same rules, so that a table such as Order_Details is in both the ontology and the mapping.
    Adds their class maps to *maps* and returns the Turtle for the ontology, with its counts.
    """
    names = {e["table"] for e in excluded}
    tables = [(t.table_schema, t.table_name) for t in data["tables"].itertuples(index=False) if f"{t.table_schema}.{t.table_name}" in names]
    keys, foreign, taken = _keys(data), _foreign_keys(data), {m.term for m in maps.values()}
    for table in tables:
        # A concept as Ossie names one: OrderDetails, from the term "Order Details".
        term = _local("".join(w[:1].upper() + w[1:] for w in re.split(r"[^A-Za-z0-9]+", to_term_name(table[1])) if w))
        while term in taken:
            term += "_"
        taken.add(term)
        maps[table] = r2rml.ClassMap(term, _sql_name(db, table), keys.get(table, []))
    out, values, links = [], 0, 0
    for table in tables:
        entry, of_column = maps[table], {}
        columns = data["columns"][(data["columns"]["table_schema"] == table[0]) & (data["columns"]["table_name"] == table[1])]
        used: set[str] = set()
        body = []
        for c in columns.sort_values("ordinal_position").itertuples(index=False):
            parent, pairs = foreign.get((*table, c.column_name), (None, []))
            linked = parent in maps
            name = _snake(parent[1]) if linked else _snake(c.column_name)
            if linked and any(link[2] is pairs for link in entry.links):
                of_column[c.column_name] = next(link[0] for link in entry.links if link[2] is pairs)
                continue  # another column of the same key
            if name in used:
                name = _snake(c.column_name) if linked else name
                while name in used:
                    name += "_"
            used.add(name)
            prop = of_column[c.column_name] = f"{entry.term}_{name}"
            if linked:
                entry.links.append((prop, maps[parent].term, pairs))
                kind, reach = "owl:ObjectProperty", ":" + maps[parent].term
            else:
                entry.values.append((prop, c.column_name, xsd_type(c.data_type)))
                kind, reach = "owl:DatatypeProperty", xsd_type(c.data_type)
            body += [f":{prop} a {kind}, owl:FunctionalProperty ;", f"    rdfs:domain :{entry.term} ; rdfs:range {reach} ;",
                     f"    rdfs:label {_lit(name)}@en .", ""]
        identity = " ".join(dict.fromkeys(f":{of_column[k]}" for k in entry.key if k in of_column))
        out += [f":{entry.term} a owl:Class ;", f"    rdfs:label {_lit(entry.term)}@en ;",
                f"    rdfs:comment {_lit(f'Business entity represented by table {table[1]}')}@en" + (f" ;\n    owl:hasKey ( {identity} ) ." if identity else " ."), "", *body]
        values, links = values + len(entry.values), links + len(entry.links)
    # A table Ossie did take cannot refer to one it left out, so those links are missing from its side too.
    for (*child, _), (parent, pairs) in foreign.items():
        entry = maps.get(tuple(child))
        if entry is None or tuple(child) in tables or parent not in tables or any(link[2] is pairs for link in entry.links):
            continue
        prop = f"{entry.term}_{_snake(parent[1])}"
        while prop in {name for name, *_ in [*entry.values, *entry.links]}:
            prop += "_"
        entry.links.append((prop, maps[parent].term, pairs))
        links += 1
        out += [f":{prop} a owl:ObjectProperty, owl:FunctionalProperty ;", f"    rdfs:domain :{entry.term} ; rdfs:range :{maps[parent].term} ;",
                f"    rdfs:label {_lit(_snake(parent[1]))}@en .", ""]
    return {"turtle": "\n".join(out), "classes": len(tables), "datatypeProperties": values, "objectProperties": links}


def _maps_from_catalog(db: Any, data: dict[str, Any]) -> list[r2rml.ClassMap]:
    """Class maps for the sketch, which has a class for every table and a property for every column."""
    cls, prop = _sketch_names(data)
    keys, foreign = _keys(data), _foreign_keys(data)
    out = {t: r2rml.ClassMap(name, _sql_name(db, t), keys.get(t, [])) for t, name in cls.items()}
    for c in data["columns"].itertuples(index=False):
        column = (c.table_schema, c.table_name, c.column_name)
        if column not in prop:
            continue
        target = foreign.get(column)
        if target and target[0] in cls:
            out[column[:2]].links.append((prop[column], cls[target[0]], target[1]))
        else:
            out[column[:2]].values.append((prop[column], c.column_name, xsd_type(c.data_type)))
    return list(out.values())


def r2rml_mapping(db: Any, data: dict[str, Any], maps: list[r2rml.ClassMap], base: str) -> dict[str, Any]:
    """The mapping, and the tables it leaves out with the reason for each."""
    usable = [m for m in maps if m.key]
    done = {m.table for m in usable}
    keys = _keys(data)
    skipped = [
        {"table": f"{t.table_schema}.{t.table_name}".lstrip("."),
         "reason": "no class in the ontology" if (t.table_schema, t.table_name) in keys else "no primary key to name its rows by"}
        for t in data["tables"].itertuples(index=False) if _sql_name(db, (t.table_schema, t.table_name)) not in done
    ]
    terms = {m.term for m in usable}
    said = {(m.table, column) for m in usable for _, column, _ in m.values}
    said |= {(m.table, child) for m in usable for _, _, pairs in m.links for child, _ in pairs}
    unsaid = [f"{c.table_name}.{c.column_name} ({c.data_type})" for c in data["columns"].itertuples(index=False)
              if (table := _sql_name(db, (c.table_schema, c.table_name))) in done and (table, c.column_name) not in said]
    return {
        "turtle": r2rml.turtle(usable, base, db._getinfo(28)),  # SQL_IDENTIFIER_CASE
        "queryTurtle": r2rml.turtle(usable, base, db._getinfo(28), queries=True, quote=db._quote),
        "tables": len(done), "columns": sum(len(m.values) for m in usable),
        "links": sum(1 for m in usable for _, target, _ in m.links if target in terms), "skipped": skipped, "columnsLeftOut": unsaid,
    }


def things(maps: list[r2rml.ClassMap]) -> list[dict[str, Any]]:
    """The ontology in a few words: each kind of thing, what is known of it, and what it is linked to."""
    mapped = {m.term for m in maps if m.key}
    return [{"term": m.term, "named": bool(m.key), "isA": m.is_a, "values": [p.removeprefix(m.term + "_") for p, _, _ in m.values],
             "links": [{"name": p.removeprefix(m.term + "_"), "to": target} for p, target, _ in m.links if target in mapped]} for m in maps]


def default_base(db: Any, meta: dict[str, Any]) -> str:
    """A placeholder under example.com, the domain reserved for examples; the page asks for the real one."""
    parts = [meta.get("catalog") or db._catalog, *(meta.get("schemas") or [])[:1]]
    return "http://example.com/" + "".join(re.sub(r"[^A-Za-z0-9._-]+", "-", p) + "/" for p in parts if p)


def _virtuoso(db: Any) -> bool:
    return "virtuoso" in (db.dbms_name or "").casefold()


def _starting_base(s: Session) -> str:
    """Where the base IRI starts: on the server itself for Virtuoso, which can serve it, else a placeholder."""
    placeholder = default_base(s.db, s.meta)
    if not _virtuoso(s.db):
        return placeholder
    try:
        name = "-".join(p for p in placeholder.removeprefix("http://example.com/").split("/") if p) or "data"
        return linkeddata.home(linkeddata.Remote(s.db)) + name + "-rdf/"
    except Exception:  # noqa: BLE001 - an account that may not read the server's settings
        return placeholder


def api_ontology(body: dict[str, Any]) -> dict[str, Any]:
    s = _need_session()
    try:
        base = r2rml.base_iri(body.get("base") or s.cache.get("base") or _starting_base(s))
    except ValueError as exc:
        raise ApiError(str(exc), 400, "ValueError") from exc
    links: list[ontologies.Link] = s.cache.get("links") or []
    splits = s.cache.get("splits") or {}
    state = (base, tuple(links), infer := s.cache.get("infer") is True, repr(sorted(splits.items())))
    if s.cache.get("ontologyState") == state:
        return _with_edits(s)
    result: dict[str, Any] = {"base": base, "publishable": _virtuoso(s.db)}
    try:
        result["ossie"] = s.cache.get("ossie") or ossie_documents(s.db, s.data)
        s.cache["ossie"] = result["ossie"]
        result["owl"] = {**ossie_to_owl(result["ossie"]["ontology"], s.db.database_name, base), "derivedFrom": "ossie"}
        maps = _maps_from_ossie(s.db, s.data, result["ossie"])
        added = add_tables_ossie_left_out(s.db, s.data, maps, result["ossie"]["excluded"])
        result["owl"]["turtle"] += "\n" + added["turtle"]
        for count in ("classes", "datatypeProperties", "objectProperties"):
            result["owl"][count] += added[count]
        maps = list(maps.values())
    except Exception as exc:  # noqa: BLE001 - the converter can fail on key shapes it does not handle
        traceback.print_exc()
        result["ossie"] = {"error": f"{type(exc).__name__}: {exc}"[:400]}
        sketch = draft_ontology(s.db, s.data, s.meta.get("catalog"), base)
        result["owl"] = {"turtle": sketch, "classes": sketch.count("a owl:Class"), "datatypeProperties": sketch.count("a owl:DatatypeProperty"),
                         "objectProperties": sketch.count("a owl:ObjectProperty"), "derivedFrom": "catalog"}
        maps = _maps_from_catalog(s.db, s.data)
    result["infer"] = infer
    before = maps
    for finding, moved in splits.values():
        if any(m.term == finding.term and set(moved) <= {v[0] for v in m.values} for m in maps):
            maps, result["owl"]["turtle"] = twothings.split(maps, result["owl"]["turtle"], finding, list(moved))
            result["owl"]["classes"] += 1
            result["owl"]["objectProperties"] += 1
    s.cache["unsplit"] = before
    result["owl"]["turtle"] = tbox.complete(result["owl"]["turtle"], base, s.db.database_name, maps)
    if links:
        added = list(ONTOLOGIES.values())
        if not infer:
            ontologies.map_shared(links, maps)
        derived = rules.derive(links, maps, added, base)
        result["links"] = {"count": len(links), "turtle": ontologies.cross_references(links, maps, added, base)}
        result["rules"] = {"count": len(derived), "macros": rules.macros(derived, base + "library"), "spin": rules.spin(derived), "shacl": rules.shacl(derived)}
        s.cache["rules"] = derived
    else:
        s.cache["rules"] = []
    result["r2rml"] = r2rml_mapping(s.db, s.data, maps, base)
    result["things"] = things(maps)
    s.cache.update(ontology=result, ontologyState=state, base=base, maps=maps)
    s.cache.pop("plan", None)
    return _with_edits(s)


# --- documents edited by hand -----------------------------------------------------------------------------


def _generated(result: dict[str, Any], doc: str, form: str = "") -> str:
    """The document as the demo would write it now; empty if it would not."""
    if doc == "ontology":
        return result["owl"]["turtle"]
    if doc == "r2rml":
        return result["r2rml"]["queryTurtle" if form == "query" else "turtle"]
    return result.get("links", {}).get("turtle", "") if doc == "links" else result.get("rules", {}).get(doc, "")


def _with_edits(s: Session) -> dict[str, Any]:
    result, kept = s.cache["ontology"], s.cache.get("edits") or {}
    notes = {doc: list(e.warnings) for doc, e in kept.items()}
    if "r2rml" in kept or "ontology" in kept:  # either can fall out with the other, so this is worked out anew
        base = result["base"]
        terms = kept["r2rml"].terms if "r2rml" in kept else {f"{base}ontology#{t['term']}" for t in ontologies.targets(_maps(s))}
        missing = edits.undeclared(_in_use(s, result, "ontology"), terms, base)
        if missing:
            notes["r2rml" if "r2rml" in kept else "ontology"].append(
                f"The mapping uses {', '.join(missing[:6])}{' and others' if len(missing) > 6 else ''}, which the ontology does not describe.")
    return {**result, "edits": {
        doc: {"text": e.text, "form": e.form, "warnings": notes[doc], "stale": _generated(result, doc, e.form) != e.of, "name": edits.NAMES[doc]}
        for doc, e in kept.items()}}


def _in_use(s: Session, result: dict[str, Any], doc: str) -> str:
    edit = (s.cache.get("edits") or {}).get(doc)
    return edit.text if edit else _generated(result, doc)


def _source_columns(s: Session) -> Any:
    """Asks the source which columns a table, or a query in brackets, has. No rows are read."""
    def ask(reads: str) -> list[str]:
        sql = f"SELECT * FROM {reads}{' x' if reads.startswith('(') else ''} WHERE 1 = 0"
        ok, why = is_read_only(sql, s.db.dialect)
        if not ok:
            raise edits.EditError(f"this cannot be read: {why}")
        try:
            return [str(c) for c in s.db.execute(sql, timeout_s=KEY_CHECK_S).columns]
        except StatementTimeout as exc:
            raise edits.EditError("the source took too long to describe this.") from exc
        except pyodbc.Error as exc:
            raise edits.EditError(f"the source refused this: {_pyodbc_message(exc)}") from exc

    return ask


def _read_mapping(s: Session, text: str, base: str) -> edits.Mapping:
    return edits.read_mapping(text, base, dialect=s.db.dialect, read_only=is_read_only, columns=_source_columns(s), virtuoso=_virtuoso(s.db))


def api_edit(body: dict[str, Any]) -> dict[str, Any]:
    """Use a document as edited, if it passes. Cross-references go back into the form they came from."""
    s = _need_session()
    result = api_ontology({})
    doc, text, form = str(body.get("doc")), str(body.get("text") or "").replace("\r\n", "\n"), "query" if body.get("form") == "query" else "table"
    base, now = result["base"], _generated(result, doc, form)
    if doc not in edits.NAMES or not now:
        raise ApiError("There is no such document to edit now.", 400, "EditError")
    warnings, terms = [], set()
    try:
        if doc == "links":
            s.cache["links"] = ontologies.check(edits.read_links(text, base, now), _maps(s), list(ONTOLOGIES.values()))
            return api_ontology({})
        if doc == "ontology":
            lacking = tbox.unfinished(text, base) if edits.parse(text) else {}
            if lacking:
                term, what = next(iter(lacking.items()))
                warnings = [f"{term} lacks {' and '.join(what)}" + (f", and {len(lacking) - 1} more terms lack something" if len(lacking) > 1 else "") + "."]
        elif doc == "macros":
            edits.check_macros(text, linkeddata.Names(base).library("macros") if _virtuoso(s.db) else base + "library")
        elif doc == "r2rml":
            read = _read_mapping(s, text, base)
            warnings, terms = read.warnings, read.terms
            if _virtuoso(s.db):
                _publishing(lambda _s, remote: {"quadMaps": linkeddata.compile_mapping(remote, linkeddata.Names(base), edits.without_double(text))})
        else:
            edits.parse(text)
        if doc != "macros" and (blank := tbox.blank_nodes(text)):
            warnings = [*warnings, f"It has {blank} blank {'node' if blank == 1 else 'nodes'}, which cannot be looked up or linked to. Give {'it an IRI' if blank == 1 else 'them IRIs'}."]
    except edits.EditError as exc:
        raise ApiError(str(exc), 400, f"line {exc.line}" if exc.line else "EditError") from exc
    except (ontologies.OntologyError, linkeddata.LinkedDataError) as exc:
        raise ApiError(str(exc), 400, type(exc).__name__) from exc
    kept = s.cache.setdefault("edits", {})
    kept.pop(doc, None)
    if text.strip() != now.strip():
        kept[doc] = edits.Edit(text, now, form if doc == "r2rml" else "", terms, warnings)
    s.cache.pop("plan", None)
    return _with_edits(s)


def api_edit_settle(body: dict[str, Any]) -> dict[str, Any]:
    """What to do about an edit: ``keep`` it as it is, take the ``new`` one, or show the ``difference`` or a ``merge`` of the two."""
    s = _need_session()
    result, doc = api_ontology({}), str(body.get("doc"))
    edit = (s.cache.get("edits") or {}).get(doc)
    if edit is None:
        raise ApiError("This document is not edited.", 400, "EditError")
    now, how = _generated(result, doc, edit.form), body.get("how")
    if how == "difference":
        return {"difference": edits.difference(now, edit.text)}
    if how == "merge":
        text, clashes = edits.merge(edit.of, edit.text, now)
        return {"text": text, "clashes": clashes}
    if how == "new":
        s.cache["edits"].pop(doc)
    elif how == "keep":
        edit.of = now
    s.cache.pop("plan", None)
    return _with_edits(s)


# --- reusing other ontologies -----------------------------------------------------------------------------

# Kept between sources: an ontology does not depend on which database is open.
ONTOLOGIES: dict[str, ontologies.Ontology] = {}
PREFIXES = ontologies.Prefixes()


def api_prefixes(body: dict[str, Any]) -> dict[str, Any]:
    """What a prefix, an IRI, or part of either could mean, by prefix.cc."""
    try:
        return {"matches": PREFIXES.search(str(body.get("text") or "")[:300])}
    except ontologies.OntologyError as exc:
        raise ApiError(str(exc), 400, "OntologyError") from exc


def _maps(s: Session) -> list[r2rml.ClassMap]:
    if "maps" not in s.cache:
        api_ontology({})
    return s.cache["maps"]


def _row_facts(s: Session, finding: twothings.Finding, m: r2rml.ClassMap) -> dict[str, Any]:
    """How many rows have the second thing, whether its name repeats, and one row to show. Kept, as it asks the source."""
    column = {p: c for p, c, _ in m.values}
    part, own, q = column[finding.naming], column.get(finding.own_naming), s.db._quote.strip()
    kept = s.key_checks.setdefault(("facts", m.table, part), {})
    if kept:
        return kept

    def quoted(name: str) -> str:
        return q + name.replace(q, q * 2) + q if q else name

    try:
        counted = s.db.execute(f"SELECT COUNT(*) AS n, COUNT({quoted(part)}) AS m FROM {m.table}", timeout_s=KEY_CHECK_S)
        kept.update(rows=int(counted.iloc[0, 0]), have=int(counted.iloc[0, 1]))
        kept["repeat"] = bool(len(s.db.execute(limited_select(
            s.db.dialect, f"{m.table} WHERE {quoted(part)} IS NOT NULL GROUP BY {quoted(part)} HAVING COUNT(*) > 1", 1, quoted(part)), timeout_s=KEY_CHECK_S)))
        shown = [part, *([own] if own else [])]
        row = s.db.execute(limited_select(s.db.dialect, f"{m.table} WHERE {quoted(part)} IS NOT NULL", 1, ", ".join(map(quoted, shown))), timeout_s=KEY_CHECK_S)
        if len(row):
            kept["example"] = {"part": jsonable(row.iloc[0, 0]), "own": jsonable(row.iloc[0, 1]) if own else None}
    except (pyodbc.Error, StatementTimeout, ValueError):
        kept.setdefault("rows", None)  # the question stands without them
    except jobs.Cancelled:
        kept.clear()  # to be asked in full another time
        raise
    return kept


def _seen_twice(s: Session, added: list[ontologies.Ontology]) -> list[twothings.Finding]:
    """What is found now, and what was split before, so that a split can be undone whatever ontologies are left."""
    found = {f.term: f for f in twothings.find(s.cache["unsplit"], added)}
    here = {m.term for m in s.cache["unsplit"]}
    return list((found | {t: f for t, (f, _) in (s.cache.get("splits") or {}).items() if t in here}).values())


def _findings(s: Session, added: list[ontologies.Ontology]) -> list[dict[str, Any]]:
    out, splits, left = [], s.cache.get("splits") or {}, s.cache.get("left") or set()
    _maps(s)
    for finding in _seen_twice(s, added):
        m = next(m for m in s.cache["unsplit"] if m.term == finding.term)
        state = "split" if finding.term in splits else "left" if finding.term in left else "open"
        out.append(twothings.describe(finding, state=state, facts=_row_facts(s, finding, m), chosen=list(splits[finding.term][1]) if state == "split" else list(finding.moved),
                                      partTerm=twothings.part_term(finding.term, finding.word, set())))
    return out


def api_split(body: dict[str, Any]) -> dict[str, Any]:
    """Keep the two things of a table apart (``split``, with the properties in ``moved``), as one (``left``), or ask again (``open``)."""
    s, term, state = _need_session(), str(body.get("term")), body.get("state")
    _maps(s)
    finding = next((f for f in _seen_twice(s, list(ONTOLOGIES.values())) if f.term == term), None)
    if finding is None:
        raise ApiError(f"{term} is not a table with two things in it.", 400, "SplitError")
    splits, left = s.cache.setdefault("splits", {}), s.cache.setdefault("left", set())
    splits.pop(term, None)
    left.discard(term)
    if state == "split":
        allowed = {*finding.moved, *finding.unsure}
        moved = tuple(dict.fromkeys([finding.naming, *(str(p) for p in body.get("moved") or finding.moved)]))
        if not set(moved) <= allowed:
            raise ApiError("Only the columns offered can be moved.", 400, "SplitError")
        splits[term] = (finding, moved)
    elif state == "left":
        left.add(term)
    # Matches of properties that have moved, or gone back, no longer have anything to say.
    links, s.cache["links"] = s.cache.get("links") or [], []
    still = {t["term"] for t in ontologies.targets(api_ontology({}) and s.cache["maps"])}
    s.cache["links"] = [x for x in links if x.own in still]
    return api_ontology({})


def _reuse_state(s: Session) -> dict[str, Any]:
    maps, added = _maps(s), list(ONTOLOGIES.values())
    suggested, gaps = ontologies.suggest(maps, added)
    chosen: dict[str, list[dict[str, str]]] = {}
    for x in s.cache.get("links") or []:
        chosen.setdefault(x.own, []).append({"iri": x.iri, "relation": x.relation})
    return {"findings": _findings(s, added), "ontologies": ontologies.describe(added), "targets": ontologies.targets(maps),
            "suggested": suggested, "gaps": gaps, "infer": s.cache.get("infer") is True,
            "chosen": chosen}


def api_reuse(body: dict[str, Any]) -> dict[str, Any]:
    """What can be reused. With ``add``, an ontology's IRI or prefix, or ``remove``, its IRI, after doing that."""
    s = _need_session()
    try:
        if body.get("add"):
            added = ontologies.load(PREFIXES.resolve(str(body["add"])))
            added.prefix = PREFIXES.of(added.iri)
            jobs.checkpoint()
            ONTOLOGIES[added.iri] = added
    except ontologies.OntologyError as exc:
        raise ApiError(str(exc), 400, "OntologyError") from exc
    if body.get("remove"):
        gone = ONTOLOGIES.pop(str(body["remove"]), None)
        if gone and s.cache.get("links"):
            s.cache["links"] = [x for x in s.cache["links"] if any(x.iri in o.terms for o in ONTOLOGIES.values())]
    return _reuse_state(s)


def api_reuse_apply(body: dict[str, Any]) -> dict[str, Any]:
    s = _need_session()
    try:
        s.cache["links"] = ontologies.check(body.get("choices") or {}, _maps(s), list(ONTOLOGIES.values()))
        s.cache["infer"] = body.get("infer") is True
    except ontologies.OntologyError as exc:
        raise ApiError(str(exc), 400, "OntologyError") from exc
    return api_ontology({})


# --- publishing as Linked Data ----------------------------------------------------------------------------


def _publisher(s: Session) -> linkeddata.Remote:
    """A session of its own, so that a failure in the middle cannot disturb the one the page reads with."""
    if _virtuoso(s.db):
        form = s.form
    elif s.target:
        form = s.target
    else:
        raise ApiError(f"RDF Views are made in Virtuoso. Choose the server to make them in: this source is {s.db.dbms_name}.", 400, "NoTarget")
    db, _ = build_connector(form, catalog=None, schemas=None, label="linked-data")
    return linkeddata.Remote(db)


# --- a Virtuoso server for the views of another database ---------------------------------------------------


def _to_attach(s: Session) -> list[attach.Table]:
    """The tables the mapping reads, as Virtuoso would ask the source for them."""
    wanted = {m.table: m for m in _maps(s) if m.key}
    elsewhere = [s.meta["catalog"]] if s.meta.get("catalog") and s.meta["catalog"] != NAV.default else []
    out = []
    for t in s.data["tables"].itertuples(index=False):
        name = _sql_name(s.db, (t.table_schema, t.table_name))
        if name not in wanted:
            continue
        standin = not t.table_schema or s.db._is_standin(t.table_schema, t.table_name)
        c = s.data["columns"]
        columns = c[(c["table_schema"] == t.table_schema) & (c["table_name"] == t.table_name)]["column_name"]
        out.append(attach.Table(name, [*elsewhere, *([] if standin else [t.table_schema]), t.table_name], wanted[name].key, list(columns)))
    return out


def _look(s: Session, remote: linkeddata.Remote) -> attach.Source:
    if s.form.get("kind", "dsn") != "dsn":
        raise linkeddata.LinkedDataError("Virtuoso reaches a source by its DSN. Connect to this one by a DSN to publish it.")
    tables = _to_attach(s)
    if not tables:
        raise linkeddata.LinkedDataError("Nothing here has a primary key, or columns chosen to identify its rows, so there are no rows that can be named.")
    owner = (s.meta.get("schemas") or [None])[0] or s.meta.get("catalog") or NAV.default or s.db.dialect
    source = attach.look(remote, (s.form.get("dsn") or "").strip(), tables, owner)
    case = remote.db._getinfo(28)
    s.cache["attached"] = {t.source: r2rml.table_name(attach.quoted(t.local), '"', case) for t in tables} if source.ready else None
    return source


def _told(s: Session, source: attach.Source, remote: linkeddata.Remote) -> dict[str, Any]:
    return {"dsn": s.target.get("dsn"), "dbms": remote.db.dbms_name.strip(), "source": source.dsn, "sourceDbms": s.db.dbms_name.strip(), "visible": source.visible, "known": source.known, "ready": source.ready,
            "login": (s.form.get("user") or "").strip(), "ours": len(attach.ours(remote)),
            "tables": [{"name": t.remote[-1], "local": t.name, "attached": t.attached} for t in source.tables]}


def api_target(body: dict[str, Any]) -> dict[str, Any]:
    """Choose the Virtuoso server to publish in, and see what it can already read. Changes nothing there."""
    s = _need_session()
    if _virtuoso(s.db):
        raise ApiError("This source is Virtuoso itself, so the views are made there.", 400, "TargetError")
    if body.get("form"):
        allowed = {"WideAsUTF16"} & {a for a in connection_policy()["dsnAttributes"]}
        s.target = {"kind": "dsn", "attributes": "WideAsUTF16=Yes" if allowed else "", **{k: body["form"].get(k) for k in ("dsn", "user", "password", "useStored")}}

    def action(s: Session, remote: linkeddata.Remote) -> dict[str, Any]:
        if not _virtuoso(remote.db):
            name = remote.db.dbms_name.strip()
            s.target = {}
            raise linkeddata.LinkedDataError(f"RDF Views are made in Virtuoso, and this is {name}. Choose a DSN of a Virtuoso server.")
        base = s.cache.get("base") or default_base(s.db, s.meta)
        if base.startswith("http://example.com/"):  # a placeholder no longer: this server can answer for its own addresses
            name = "-".join(p for p in base.removeprefix("http://example.com/").split("/") if p)
            if name in ("", "main"):  # what SQLite calls every database says nothing
                name = (s.form.get("dsn") or "data").strip()
            s.cache["base"] = linkeddata.home(remote) + re.sub(r"[^A-Za-z0-9._~-]+", "-", name) + "-rdf/"
        return {**_told(s, _look(s, remote), remote), "ontology": api_ontology({})}

    try:
        return _publishing(action)
    except ApiError:
        if body.get("form"):
            s.target = {}
        raise


def api_target_attach(body: dict[str, Any]) -> dict[str, Any]:
    def action(s: Session, remote: linkeddata.Remote) -> dict[str, Any]:
        source = _look(s, remote)
        if not source.known and s.form.get("useStored"):
            raise linkeddata.LinkedDataError("The stored local credential is not passed on to another server. Connect to the source with its own login.")
        done = attach.attach(remote, source, (s.form.get("user") or "").strip(), s.form.get("password") or "", max(1, int(body.get("most") or 3)))
        return {**done, **_told(s, _look(s, remote), remote)}

    return _publishing(action, changes=True)


def api_target_detach(_: dict[str, Any]) -> dict[str, Any]:
    def action(s: Session, remote: linkeddata.Remote) -> dict[str, Any]:
        with jobs.commit("The tables are being detached. Stopping now would leave that in part, so this finishes."):
            return {**attach.detach(remote), **_told(s, _look(s, remote), remote)}

    return _publishing(action, changes=True)


def _publishing(action: Any, changes: bool = False) -> dict[str, Any]:
    """Do *action* with a session of its own on the server that publishes. If it *changes* that, no statement of it is cut off."""
    s = _need_session()
    remote = _publisher(s)
    try:
        with jobs.whole() if changes else contextlib.nullcontext():
            return action(s, remote)
    except (linkeddata.LinkedDataError, edits.EditError) as exc:
        raise ApiError(str(exc), 400, "LinkedDataError") from exc
    except pyodbc.Error as exc:
        raise ApiError(_pyodbc_message(exc), 400, "pyodbc.Error") from exc
    finally:
        remote.db.close()


def _for_virtuoso(maps: list[r2rml.ClassMap]) -> list[r2rml.ClassMap]:
    """*maps* without a datatype on floating-point columns, whose values then keep the column's own type.

    Asked for xsd:double, Virtuoso refuses a REAL column and gives plain text for a DOUBLE PRECISION one.
    """
    return [replace(m, values=[(p, c, "" if t == "xsd:double" else t) for p, c, t in m.values]) for m in maps]


def api_views_plan(_: dict[str, Any]) -> dict[str, Any]:
    """The quad maps as Virtuoso would make them, and what publishing them would do. Changes nothing."""

    def action(s: Session, remote: linkeddata.Remote) -> dict[str, Any]:
        s.cache.pop("plan", None)
        base = api_ontology({})["base"]
        if not linkeddata.is_ours(remote, linkeddata.Names(base)):
            new = drawn(s, remote)
            return {**new, "published": False, "freeBase": linkeddata.free_base(remote, base) if new["collisions"] else ""}
        there, in_place = linkeddata.published_version(remote, linkeddata.Names(base)), linkeddata.in_place(remote, linkeddata.Names(base))
        try:
            new = drawn(s, remote)
        except linkeddata.LinkedDataError as exc:  # what is there can still be removed
            return {"base": base, "published": True, "current": False, "problem": str(exc), "inPlace": in_place}
        return {**new, "published": True, "current": there == s.cache["plan"].fingerprint, "collisions": [], "inPlace": in_place, "freeBase": linkeddata.free_base(remote, base)}

    def drawn(s: Session, remote: linkeddata.Remote) -> dict[str, Any]:
        result = api_ontology({})
        base = result["base"]
        edited = s.cache.get("edits") or {}
        stale = [e["name"] for e in result["edits"].values() if e["stale"]]
        if stale:
            raise linkeddata.LinkedDataError(f"Edited by hand, but the demo would now write it differently: {', '.join(n.lower() for n in stale)}. Choose which version to use first.")
        usable, attached = [m for m in _maps(s) if m.key], None
        if not _virtuoso(s.db):
            if not _look(s, remote).ready:
                raise linkeddata.LinkedDataError("Virtuoso cannot read all of these tables yet. Attach them first.")
            attached = s.cache["attached"]
            usable = [replace(m, table=attached[m.table]) for m in usable]
        if "r2rml" in edited:
            try:
                read = _read_mapping(s, edited["r2rml"].text, base)
            except edits.EditError as exc:
                raise linkeddata.LinkedDataError(str(exc)) from exc
            classes = [c.removeprefix(base + "ontology#") for c in read.classes if c.startswith(base + "ontology#")]
            tables, mapping = read.tables, edits.without_double(edited["r2rml"].text)
            if attached is not None:
                mapping = edits.retarget(mapping, attached, s.db.dialect)
                tables = list(dict.fromkeys(attached.get(t) or next((v for k, v in attached.items() if k.replace('"', "").casefold() == t.replace('"', "").casefold()), t) for t in tables))
            if not classes:
                raise linkeddata.LinkedDataError("The edited mapping gives its rows no class of this ontology, so there would be nothing to look up.")
        elif usable:
            classes, tables, mapping = [m.term for m in usable], list(dict.fromkeys(m.table for m in usable)), r2rml.turtle(_for_virtuoso(usable), base, remote.db._getinfo(28))
        else:
            raise linkeddata.LinkedDataError("Nothing here has a primary key, or columns chosen to identify its rows, so there are no rows that can be named.")
        plan = linkeddata.prepare(remote, base=base, ontology_ttl=_in_use(s, result, "ontology") + "\n" + result.get("links", {}).get("turtle", ""),
                                  mapping_ttl=mapping, classes=classes, tables=tables, rules=s.cache["rules"],
                                  written={k: e.text for k, e in edited.items() if k in ("macros", "spin", "shacl")})
        s.cache["plan"] = plan
        return {"base": base, "quadMaps": plan.quad_maps, "classes": len(plan.classes), "reused": len(s.cache.get("links") or []),
                "engines": plan.engines, "unsupported": linkeddata.unsupported(remote, plan.engines) if plan.rules else {}, "rules": len(plan.rules), "edited": [e["name"] for e in result["edits"].values()], "infer": result["infer"],
                "privateTables": plan.private_tables, "collisions": plan.collisions,
                "graphs": {"data": plan.names.data, "ontology": plan.names.ontology, "mapping": plan.names.mapping}}

    return _publishing(action)


def api_views_publish(body: dict[str, Any]) -> dict[str, Any]:
    def action(s: Session, remote: linkeddata.Remote) -> dict[str, Any]:
        plan = s.cache.get("plan")
        if plan is None or plan.names.base != body.get("base"):
            raise linkeddata.LinkedDataError("Review the quad maps for this base IRI first.")
        linkeddata.refuse_nearly_empty(remote, plan.tables)  # the figure may have changed since the review
        damage = _damage(remote)
        if damage:
            return {"published": False, "kept": body.get("replace") is True, **damage, "entities": [], "checks": [], "trials": []}
        s.cache.pop("plan")
        done = (linkeddata.replace if body.get("replace") is True else linkeddata.publish)(remote, plan, open_tables=body.get("openTables") is True, engine=str(body.get("engine") or ""))
        if done["published"]:
            done["inPlace"] = linkeddata.in_place(remote, plan.names, done["entities"])
        return _checked(remote, done)

    return _publishing(action, changes=True)


def api_views_remove(body: dict[str, Any]) -> dict[str, Any]:
    def action(_: Session, remote: linkeddata.Remote) -> dict[str, Any]:
        damage = _damage(remote)
        if damage:
            return {"removed": False, **damage}
        with jobs.commit("The views are being taken down. Stopping now would leave them in part, so this finishes."):
            return _checked(remote, linkeddata.remove(remote, str(body.get("base") or "")))

    return _publishing(action, changes=True)


CHECK = "Check Virtuoso's record of its views"


def _damage(remote: linkeddata.Remote) -> dict[str, Any] | None:
    """What is wrong with Virtuoso's record of its views, if anything. Changing a view then would fail, and make it worse."""
    found = virtuoso_metadata.diagnose(remote)
    if found["sound"]:
        return None
    return {"damage": found, "steps": [{"name": CHECK, "status": "failed", "detail": "It is damaged, so nothing was changed."}]}


def _checked(remote: linkeddata.Remote, done: dict[str, Any]) -> dict[str, Any]:
    """*done*, and whether it left Virtuoso's record sound."""
    found = virtuoso_metadata.diagnose(remote)
    step = {"name": CHECK, "status": "done" if found["sound"] else "failed", "detail": "sound, before and after" if found["sound"] else "sound before, damaged after: " + "; ".join(found["problems"])[:400]}
    return {**done, "steps": [*done["steps"], step], **({} if found["sound"] else {"damage": found})}


def api_metadata(body: dict[str, Any]) -> dict[str, Any]:
    """Check Virtuoso's record of its views. With ``repair``, "loose" takes out pieces no view uses, "virtuoso" runs Virtuoso's own repair."""
    actions = {None: virtuoso_metadata.diagnose, "loose": virtuoso_metadata.mend, "virtuoso": virtuoso_metadata.virtuosos_own}
    if body.get("repair") not in actions:
        raise ApiError("There is no such repair.", 400, "MetadataError")
    if not body.get("repair"):
        return _publishing(lambda _, remote: virtuoso_metadata.diagnose(remote), changes=True)

    def action(_: Session, remote: linkeddata.Remote) -> dict[str, Any]:
        with jobs.commit("The repair is under way. Stopping now could leave more damage, so this finishes."):
            return actions[body.get("repair")](remote)

    return _publishing(action, changes=True)


ROUTES = {
    "/api/env": api_env,
    "/api/catalogs": api_catalogs,
    "/api/open": api_open,
    "/api/schemas": api_schemas,
    "/api/objects": api_objects,
    "/api/object": api_object,
    "/api/join": api_join,
    "/api/procedure": api_procedure,
    "/api/definition": api_definition,
    "/api/connect": api_connect,
    "/api/select": api_select,
    "/api/tables": api_tables,
    "/api/table": api_table,
    "/api/query": api_query,
    "/api/extract": api_extract,
    "/api/ontology": api_ontology,
    "/api/edit": api_edit,
    "/api/edit/settle": api_edit_settle,
    "/api/prefixes": api_prefixes,
    "/api/split": api_split,
    "/api/reuse": api_reuse,
    "/api/reuse/apply": api_reuse_apply,
    "/api/target": api_target,
    "/api/target/attach": api_target_attach,
    "/api/target/detach": api_target_detach,
    "/api/views/plan": api_views_plan,
    "/api/views/publish": api_views_publish,
    "/api/views/remove": api_views_remove,
    "/api/metadata": api_metadata,
}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "AutoOntologyODBCDemo/1"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet, and never log bodies
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].strip("[]").casefold()
        return host in LOCAL_HOSTS

    def _send(self, status: int, payload: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, status: int, obj: Any) -> None:
        self._send(status, json.dumps(obj, default=str).encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._json(403, {"error": "Host not allowed"})
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, (HERE / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/env":
            return self._call(api_env, {})
        self._json(404, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok() or self.headers.get("X-Requested-With") != "odbc-demo":
            return self._json(403, {"error": "Forbidden"})
        name = (self.headers.get("X-Job") or "")[:64]
        if self.path == "/api/cancel":  # takes no lock, as what it stops holds them
            return self._json(200, jobs.cancel(name))
        handler = ROUTES.get(self.path.split("?")[0])
        if handler is None:
            return self._json(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json(400, {"error": "Bad JSON"})
        self._call(handler, body, name)

    def _call(self, handler: Any, body: dict[str, Any], name: str = "") -> None:
        try:
            with jobs.job(name):
                done = handler(body)
            self._json(200, done)
        except jobs.Cancelled:
            self._json(409, {"error": "Cancelled.", "kind": "Cancelled"})
        except ApiError as exc:
            self._json(exc.status, {"error": str(exc), "kind": exc.kind})
        except ODBCConfigurationError as exc:
            self._json(400, {"error": str(exc), "kind": "ODBCConfigurationError"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"error": str(exc), "kind": type(exc).__name__})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    dm = driver_manager()
    print(f"Auto-Ontology ODBC demo: http://localhost:{args.port}/", flush=True)
    print(f"driver manager: {dm['name']} (pyodbc {dm['pyodbc']}, SQLWCHAR {dm['sqlwchar_size']}, "
          f"ODBC_APP_UNICODE_TYPE={dm['app_unicode_type']})", flush=True)
    policy = connection_policy()
    print("approved: drivers " + (", ".join(policy["allowedDrivers"]) or "none")
          + " | File DSN folders " + (", ".join(policy["filedsnDirs"]) or "none")
          + " | DSN attributes " + (", ".join(policy["dsnAttributes"]) or "none"), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        SESSION.close()
        NAV.close()


if __name__ == "__main__":
    main()
