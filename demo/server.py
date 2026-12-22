#!/usr/bin/env python3
"""Interactive demo: Auto-Ontology's ODBC connector, driven from a browser.

A small local server (standard library only) in front of the real connector
(`auto_ontology.connectors.odbc.ODBCDatabase`) and the real catalog-extraction
step of the ingestion pipeline (`extract_tabular_db_data`). The page lets you pick
a DSN (or a File DSN, or a direct driver connection), a catalog and schemas, browse
what the driver reports, run read-only SQL, see what ingestion would receive, and
get a deterministic draft ontology as Turtle.

Run it through `run_iodbc.sh` to use pyodbc built against iODBC. Binds to
127.0.0.1 only. Passwords are held in memory for the session and never returned to
the page; the stored local credential is only offered for DSNs that resolve to
localhost, so it cannot be sent to a remote server.
"""

from __future__ import annotations

import argparse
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
import uuid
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
import rdfviews  # noqa: E402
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
        self.data: dict[str, Any] = {}
        self.meta: dict[str, Any] = {}
        self.extract_seconds = 0.0
        self.cache: dict[str, Any] = {}
        self.rdf: dict[str, Any] = {}

    def close_rdf(self) -> None:
        remote = self.rdf.get("remote")
        if remote is not None:
            try:
                remote.db.close()
            except Exception:  # noqa: BLE001
                pass
        self.rdf = {}

    def close(self) -> None:
        self.close_rdf()
        if self.db is not None:
            try:
                self.db.close()
            except Exception:  # noqa: BLE001
                pass
        self.db, self.data, self.meta, self.cache = None, {}, {}, {}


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
        self.dbs: dict[str, Any] = {}

    def close(self) -> None:
        for db in self.dbs.values():
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
        self.form, self.home, self.dbs = {}, "", {}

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
        return create_connector(url, schemas=schemas or None), redact_connection_string(url)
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


DESIGNATED_SERVERS = ["demo.openlinksw.com", "vec.demo.openlinksw.com"]


def designated_destinations(dsns: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The servers the RDF Views option targets, with the SQL port from one of the user's own DSNs if there is one."""
    out = []
    for host in DESIGNATED_SERVERS:
        match = next((d for d in dsns if _host_of(d["address"]) == host and ":" in d["address"]), None)
        out.append({"label": host, "host": host, "port": match["address"].split(":", 1)[1] if match else "", "dsn": match["name"] if match else ""})
    return out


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
        "rdfDestinations": designated_destinations(dsns),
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
        SESSION.close()
        NAV.close()
        home = next((n for n in names if n.casefold() == db._catalog.casefold()), db._catalog)
        if home and home not in names:
            names.insert(0, home)
        NAV.form, NAV.home, NAV.dbs = dict(form), home, {home: db}
        return {"url": url, "dbms": db.dbms_name.strip(), "dialect": db.dialect, "catalogs": names, "home": home,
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


def api_definition(body: dict[str, Any]) -> dict[str, Any]:
    """A view's text, where the engine has the standard information_schema.views; ODBC has no call for it."""
    quoted = {k: (body.get(k) or "").replace("'", "''") for k in ("schema", "name")}
    where = f" WHERE table_name = '{quoted['name']}'" + (f" AND table_schema = '{quoted['schema']}'" if quoted["schema"] else "")
    with NAV.lock:
        db = NAV.db(body.get("catalog") or "")
        prefixes = [f"{db._quote_name(db._catalog)}."] if db._catalog and db._catalog_in_names else []
        for prefix in [*prefixes, ""]:
            try:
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
        db, url = build_connector(form, catalog=catalog, schemas=schemas, label=label)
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
        SESSION.db, SESSION.data, SESSION.extract_seconds = db, data, elapsed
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
            "counts": {
                "tables": int((tables["table_type"] == "base table").sum()) if len(tables) else 0,
                "views": int((tables["table_type"] != "base table").sum()) if len(tables) else 0,
                "columns": len(data["columns"]),
                "pks": len(data["pks"]),
                "fks": len(data["fks"]),
            },
            "extractSeconds": round(elapsed, 2),
            "sampleSql": suggested_sql(db, tables),
        }


def _need_session() -> Session:
    if SESSION.db is None:
        raise ApiError("Connect first.", 409, "NotConnected")
    return SESSION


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
        parts[key] = {"shape": [int(frame.shape[0]), int(frame.shape[1])], **frame_rows(frame, 6)}
    return {
        "databaseName": s.data.get("database_name"),
        "seconds": round(s.extract_seconds, 2),
        "parts": parts,
        "stages": [
            {"name": "Connect through ODBC", "status": "done", "detail": f"{s.db.dbms_name}, dialect {s.db.dialect}"},
            {"name": "Extract catalog (extract_tabular_db_data)", "status": "done",
             "detail": f"{len(s.data['tables'])} tables and views, {len(s.data['columns'])} columns, {len(s.data['fks'])} foreign keys in {s.extract_seconds:.1f}s"},
            {"name": "Write catalog to Postgres", "status": "not run", "detail": "needs the Auto-Ontology Postgres + pgvector store"},
            {"name": "Embed tables and columns", "status": "not run", "detail": "needs an embedding model endpoint"},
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


def draft_ontology(db: Any, data: dict[str, Any], catalog: str | None) -> str:
    tables, columns, pks, fks = data["tables"], data["columns"], data["pks"], data["fks"]
    name_counts = tables["table_name"].value_counts().to_dict() if len(tables) else {}
    cls = {
        (r.table_schema, r.table_name): _local(r.table_name if name_counts[r.table_name] == 1 else f"{r.table_schema}_{r.table_name}")
        for r in tables.itertuples(index=False)
    }
    fk_cols = {(f.table_schema, f.table_name, f.column_name): f for f in fks.itertuples(index=False)}
    prop: dict[tuple[str, str, str], str] = {
        (c.table_schema, c.table_name, c.column_name): f"{cls[(c.table_schema, c.table_name)]}_{_local(c.column_name)}"
        for c in columns.itertuples(index=False)
        if (c.table_schema, c.table_name) in cls
    }
    where = f"{db.database_name}" + (f" (catalog {catalog})" if catalog else "")
    out = [
        "@prefix : <#> .",
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
        "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .",
        "",
        "<> a owl:Ontology ;",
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
            "type": c.data_type, "sample_values": [], "is_nullable": c.is_nullable is not False, "is_unique": False,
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


def ossie_documents(db: Any, data: dict[str, Any]) -> dict[str, Any]:
    doc, excluded = native_document(db, data)
    text = yaml.safe_dump(doc, sort_keys=False)
    name = db.database_name
    ontology, mapping = convert_auto_ontology_to_ossie_ontology(text, model_name=name)
    semantic = convert_auto_ontology_to_ossie(text, model_name=name)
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


def ossie_to_owl(ontology_yaml: str, label: str) -> dict[str, Any]:
    """Translate an Ossie ontology document into an RDF ontology, in OWL terms (Turtle).

    Concepts become classes; a relationship whose role is a value type (String, Integer, ...) becomes a
    datatype property, one whose role is another concept an object property. ManyToOne and OneToOne are
    functional; OneToOne links are also inverse-functional; ``identify_by`` becomes ``owl:hasKey``.
    """
    doc = yaml.safe_load(ontology_yaml)
    components = doc.get("ontology") or []
    out = [
        "@prefix : <#> .", "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .", "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .", "",
        "<> a owl:Ontology ;", f"    rdfs:label {_lit('RDF ontology for ' + label)}@en ;",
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


def api_ontology(_: dict[str, Any]) -> dict[str, Any]:
    s = _need_session()
    if "ontology" in s.cache:
        return s.cache["ontology"]
    result: dict[str, Any] = {}
    try:
        result["ossie"] = ossie_documents(s.db, s.data)
        result["owl"] = {**ossie_to_owl(result["ossie"]["ontology"], s.db.database_name), "derivedFrom": "ossie"}
    except Exception as exc:  # noqa: BLE001 - the converter can fail on key shapes it does not handle
        traceback.print_exc()
        result["ossie"] = {"error": f"{type(exc).__name__}: {exc}"[:400]}
        sketch = draft_ontology(s.db, s.data, s.meta.get("catalog"))
        result["owl"] = {"turtle": sketch, "classes": sketch.count("a owl:Class"), "datatypeProperties": sketch.count("a owl:DatatypeProperty"),
                         "objectProperties": sketch.count("a owl:ObjectProperty"), "derivedFrom": "catalog"}
    s.cache["ontology"] = result
    return result


# --- RDF Views: prepare (no writes), deploy, roll back ---------------------------------------------------------------------


def _destination_connector(dest: dict[str, Any], catalog: str):
    """A connector to the destination server, built from what the user typed (never the stored credential)."""
    host, port = (dest.get("host") or "").strip(), str(dest.get("port") or "").strip()
    if dest.get("kind") == "dsn":
        form = {"kind": "dsn", "dsn": dest.get("dsn", ""), "attributes": dest.get("attributes", "")}
    else:
        if not host or not re.fullmatch(r"[A-Za-z0-9.\-]+", host) or not re.fullmatch(r"\d{1,5}", port):
            raise ApiError("Enter the server's host name and its SQL port.")
        form = {"kind": "driver", "driver": dest.get("driver") or "OpenLink Virtuoso ODBC Driver (Unicode)",
                "attributes": f"HOST={host}:{port}\nWideAsUTF16=Yes\n" + (dest.get("attributes") or "")}
    form.update({"user": (dest.get("user") or "").strip(), "password": dest.get("password") or "", "useStored": False})
    if not form["user"] or not form["password"]:
        raise ApiError("Enter the SQL user and password for the destination server; they are held in memory for this session only.")
    db, _ = build_connector(form, catalog=(catalog or "").strip() or None, schemas=None, label=f"rdfviews-{host or dest.get('dsn')}")
    return db, form["user"]


def _plan_payload(plan: Any) -> dict[str, Any]:
    cap = 400_000
    artifacts = {"ontology": plan.tbox, "annotations": plan.annotations, "concepts": plan.concepts_ttl, "views": plan.abox, "rules": plan.rules, "rollback": plan.drop_script}
    e = plan.effects
    return {
        "planId": plan.id, "protocol": plan.protocol, "host": plan.host, "segment": plan.segment, "tableCount": len(plan.tables),
        "patterns": rdfviews.iri_patterns(plan), "collisions": plan.collisions, "problems": plan.problems,
        "effects": {"iriClasses": len(e["iriClasses"]), "quadMaps": len(e["quadMaps"]), "createdViews": e["createdViews"], "droppedViews": e["droppedViews"],
                    "grants": e["grants"], "mappedTables": e["mappedTables"]},
        "review": plan.review,
        "concepts": {"aligned": plan.concepts.get("aligned", 0), "unaligned": plan.concepts.get("unaligned", []), "triples": plan.concepts.get("triples", 0),
                     "terms": plan.concepts.get("terms", [])[:300], "available": bool(plan.concepts_ttl)},
        "artifacts": {k: {"text": v[:cap], "size": len(v), "truncated": len(v) > cap} for k, v in artifacts.items()},
    }


def api_rdf_plan(_: dict[str, Any]) -> dict[str, Any]:
    s = _need_session()
    plan = s.rdf.get("plan")
    return {"plan": _plan_payload(plan) if plan is not None else None, "deployed": s.rdf.get("deployed")}


def api_rdf_prepare(body: dict[str, Any]) -> dict[str, Any]:
    source = _need_session()
    dest = body.get("dest") or {}
    segment = (body.get("segment") or "").strip()
    tables = [t for t in body.get("tables") or [] if t]
    catalog = (dest.get("catalog") or "").strip()
    with source.lock:
        source.close_rdf()
        db, user = _destination_connector(dest, catalog)
        try:
            present = {f"{catalog}.{r.table_schema}.{r.table_name}".casefold() for r in db.get_tables().itertuples(index=False)} if catalog else set()
            missing = [t for t in tables if present and t.casefold() not in present]
            if missing:
                raise ApiError("These tables are not on the destination server: " + ", ".join(missing[:8]) + ("…" if len(missing) > 8 else ""))
            if "ontology" not in source.cache:
                api_ontology({})
            ossie = source.cache["ontology"].get("ossie", {})
            remote = rdfviews.Remote(db, user)
            plan = rdfviews.prepare(remote, plan_id=uuid.uuid4().hex, segment=segment, tables=tables,
                                    ossie_ontology_yaml=None if ossie.get("error") else ossie.get("ontology"), label=source.db.database_name)
        except rdfviews.RdfViewError as exc:
            db.close()
            raise ApiError(str(exc), 400, "RdfViewError") from exc
        except ApiError:
            db.close()
            raise
        except Exception as exc:  # noqa: BLE001
            db.close()
            raise ApiError(_pyodbc_message(exc) if isinstance(exc, pyodbc.Error) else str(exc), 400, type(exc).__name__) from exc
        source.rdf = {"plan": plan, "remote": remote}
    return _plan_payload(plan)


def _plan_for(body: dict[str, Any]) -> tuple[Session, Any]:
    s = _need_session()
    plan = s.rdf.get("plan")
    if plan is None or plan.id != body.get("planId"):
        raise ApiError("Prepare again: there is no matching prepared plan.", 409, "NoPlan")
    if (body.get("confirmHost") or "").strip().casefold() != plan.host.casefold():
        raise ApiError(f"Type the destination host ({plan.host}) to confirm.", 400, "NotConfirmed")
    return s, plan


def api_rdf_deploy(body: dict[str, Any]) -> dict[str, Any]:
    s, plan = _plan_for(body)
    if not (body.get("approveVocabulary") and body.get("confirmIris")):
        raise ApiError("Approve the vocabulary and confirm the IRI patterns before deploying.", 400, "NotConfirmed")
    if plan.problems:
        raise ApiError("The generated scripts have problems: " + "; ".join(plan.problems[:3]), 400, "ScriptProblems")
    with s.lock:
        result = rdfviews.deploy(s.rdf["remote"], plan)
    s.rdf["deployed"] = result["deployed"]
    return result


def api_rdf_rollback(body: dict[str, Any]) -> dict[str, Any]:
    s, plan = _plan_for(body)
    with s.lock:
        return rdfviews.rollback(s.rdf["remote"], plan)


ROUTES = {
    "/api/env": api_env,
    "/api/catalogs": api_catalogs,
    "/api/open": api_open,
    "/api/schemas": api_schemas,
    "/api/objects": api_objects,
    "/api/object": api_object,
    "/api/procedure": api_procedure,
    "/api/definition": api_definition,
    "/api/connect": api_connect,
    "/api/tables": api_tables,
    "/api/table": api_table,
    "/api/query": api_query,
    "/api/extract": api_extract,
    "/api/ontology": api_ontology,
    "/api/rdfviews/prepare": api_rdf_prepare,
    "/api/rdfviews/plan": api_rdf_plan,
    "/api/rdfviews/deploy": api_rdf_deploy,
    "/api/rdfviews/rollback": api_rdf_rollback,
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
        handler = ROUTES.get(self.path.split("?")[0])
        if handler is None:
            return self._json(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json(400, {"error": "Bad JSON"})
        self._call(handler, body)

    def _call(self, handler: Any, body: dict[str, Any]) -> None:
        try:
            self._json(200, handler(body))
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
