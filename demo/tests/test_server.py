"""The demo's connections against the connector's real policy checks; nothing here reaches a database."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

DEMO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEMO))

import server  # noqa: E402

VIRTUOSO = "OpenLink Virtuoso ODBC Driver (Unicode)"
POLICY = ("ODBC_ALLOWED_DRIVERS", "ODBC_FILEDSN_DIRS", "ODBC_DSN_ATTRIBUTES")


@pytest.fixture(autouse=True)
def clean_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in POLICY:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Connection strings that got past the policy, recorded in place of connecting."""
    strings: list[str] = []

    class RecordingPyodbc:
        Error = server.pyodbc.Error

        @staticmethod
        def connect(connection_string: str, **_: object) -> None:
            strings.append(connection_string)
            raise server.pyodbc.Error("08001", "test: not connecting")

    monkeypatch.setattr("auto_ontology.connectors.odbc._import_pyodbc", lambda: RecordingPyodbc)
    return strings


def attempt(**form: str) -> str:
    """The error the page would show. Reaching the driver is also an error here, a pyodbc one."""
    with pytest.raises(server.ApiError) as caught:
        server.build_connector({"user": "u", "password": "p", **form}, catalog=None, schemas=None, label="t")
    return str(caught.value)


def test_a_plain_dsn_needs_no_approval(sent: list[str]) -> None:
    attempt(kind="dsn", dsn="Prod")
    assert sent == ["DSN=Prod;UID=u;PWD=p"]


@pytest.mark.parametrize(
    ("form", "variable"),
    [
        ({"kind": "dsn", "dsn": "Prod", "attributes": "WideAsUTF16=Yes"}, "ODBC_DSN_ATTRIBUTES"),
        ({"kind": "filedsn", "filedsn": "/tmp/x.dsn"}, "ODBC_FILEDSN_DIRS"),
        ({"kind": "driver", "driver": VIRTUOSO, "attributes": "HOST=localhost:1111"}, "ODBC_ALLOWED_DRIVERS"),
    ],
)
def test_unapproved_connections_are_refused_naming_the_setting(sent: list[str], form: dict[str, str], variable: str) -> None:
    assert variable in attempt(**form)
    assert sent == []


def test_approved_connections_reach_the_driver(sent: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ODBC_ALLOWED_DRIVERS", VIRTUOSO)
    monkeypatch.setenv("ODBC_DSN_ATTRIBUTES", "WideAsUTF16")
    monkeypatch.setenv("ODBC_FILEDSN_DIRS", str(tmp_path))
    attempt(kind="dsn", dsn="Prod", attributes="WideAsUTF16=Yes")
    attempt(kind="filedsn", filedsn=str(tmp_path / "x.dsn"))
    attempt(kind="driver", driver=VIRTUOSO, attributes="HOST=localhost:1111")
    assert [s.split("=")[0] for s in sent] == ["DSN", "FILEDSN", "Driver"]


def test_a_dsn_cannot_be_redirected_with_the_script_defaults(sent: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODBC_DSN_ATTRIBUTES", script_environment()["ODBC_DSN_ATTRIBUTES"])
    assert "Host" in attempt(kind="dsn", dsn="Prod", attributes="Host=elsewhere.example")
    assert sent == []


def test_the_rdf_views_destination_works_with_the_script_defaults(sent: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODBC_ALLOWED_DRIVERS", script_environment()["ODBC_ALLOWED_DRIVERS"])
    with pytest.raises(server.ApiError, match="not connecting"):
        server._destination_connector({"host": "localhost", "port": "1111", "user": "u", "password": "p"}, "Demo")
    assert len(sent) == 1 and "HOST=localhost:1111" in sent[0]


def script_environment(**overrides: str) -> dict[str, str]:
    """What run_iodbc.sh hands the server, with `env` run in the server's place."""
    environment = {k: v for k, v in os.environ.items() if k not in POLICY} | overrides
    done = subprocess.run(
        ["/bin/zsh", "-f", str(DEMO / "run_iodbc.sh")],
        env=environment | {"ODBC_DEMO_PYTHON": str(DEMO / "tests" / "fixtures" / "print_env.sh")},
        capture_output=True, text=True, timeout=20, check=True,
    )
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


def test_the_script_sets_defaults_and_respects_the_callers_values() -> None:
    defaults = script_environment()
    assert [defaults[name] for name in POLICY] == [VIRTUOSO, "", "WideAsUTF16"]
    chosen = script_environment(ODBC_ALLOWED_DRIVERS="", ODBC_FILEDSN_DIRS="/a", ODBC_DSN_ATTRIBUTES="Encoding")
    assert [chosen[name] for name in POLICY] == ["", "/a", "Encoding"]


def test_the_page_is_told_the_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    assert server.connection_policy() == {"allowedDrivers": [], "filedsnDirs": [], "dsnAttributes": []}
    monkeypatch.setenv("ODBC_ALLOWED_DRIVERS", f"{VIRTUOSO}, Other")
    monkeypatch.setenv("ODBC_FILEDSN_DIRS", os.pathsep.join(["/a", "/b"]))
    assert server.connection_policy()["allowedDrivers"] == [VIRTUOSO, "Other"]
    assert server.connection_policy()["filedsnDirs"] == ["/a", "/b"]


@pytest.mark.parametrize(("named", "offered"), [(True, ["HR"]), (False, ["HR", "SYS"])])
def test_named_schemas_spare_the_full_listing(monkeypatch: pytest.MonkeyPatch, named: bool, offered: list[str]) -> None:
    frames = {name: server.pd.DataFrame(columns=["table_schema", "table_name", "table_type"]) for name in ("tables", "columns", "pks", "fks")}

    class Connector:
        dbms_name, dialect, database_name, text_cast_type, _bound_catalog = "ORACLE", "oracle", "t", "VARCHAR", ""

        def get_schemas(self) -> list[str]:
            assert not named, "listed every schema although the user named some"
            return ["HR", "SYS"]

        def close(self) -> None: ...

    monkeypatch.setattr(server, "build_connector", lambda *_, **__: (Connector(), "odbc://"))
    monkeypatch.setattr(server, "extract_tabular_db_data", lambda _: frames)
    monkeypatch.setattr(server, "suggested_sql", lambda *_: "")
    monkeypatch.setattr(server, "SESSION", server.Session())
    result = server.api_connect({"form": {"dsn": "Oracle"}, "schemas": ["HR"], "schemasNamed": named})
    assert result["schemasAvailable"] == offered


# ----------------------------------------------------------------------
# Lookups: catalog, then the schemas in it, then the objects in both; % is all
# ----------------------------------------------------------------------


class Driver:
    """A connector stand-in that answers ODBC catalog calls and records them."""

    dbms_name, dialect, _catalog_in_names = "Test", "postgres", True

    def __init__(self, catalog: str, rows: dict[str, list[tuple]], literal: bool = False) -> None:
        self._catalog, self.rows, self.literal = catalog, rows, literal
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.closed = False

    def _getinfo(self, _: int) -> str:
        return "me"

    def _catalog_names(self) -> list[str]:
        return [r[0] for r in self.rows.get("catalogs", [])]

    def _catalog_args(self) -> dict[str, str]:
        return {"catalog": self._catalog} if self._catalog else {}

    def _pattern(self, value: str) -> str:
        return value.replace("_", "\\_")

    def _in_scope(self, catalog: str | None) -> bool:
        return not catalog or not self._catalog or catalog == self._catalog

    def _table_type(self, raw: str) -> str:
        return "view" if "VIEW" in raw else "base table"

    def qualify(self, schema: str | None, name: str) -> str:
        return ".".join(filter(None, (self._catalog, schema, name)))

    def _catalog_rows(self, function: str, *, probe: bool = False, **names: str) -> list[tuple]:
        self.calls.append((function, names))
        if (names.get("catalog"), names.get("schema"), names.get("table")) == ("", "%", ""):
            return self.rows.get("schemas", [])
        found = self.rows.get(function, [])
        if isinstance(found, Exception):
            raise found
        return [] if self.literal and any("\\" in v for v in names.values() if v) else found

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch):
    """Connects the lookups to a given driver; other catalogs get a driver of their own."""
    opened: list[Driver] = []

    def start(first: Driver) -> tuple[dict, list[Driver]]:
        def build(form: dict, *, catalog: str | None, schemas: object, label: str) -> tuple[Driver, str]:
            driver = first if not opened else Driver(catalog or "", {"tables": [(catalog, "own", "T", "TABLE")]})
            opened.append(driver)
            return driver, "odbc://"

        monkeypatch.setattr(server, "build_connector", build)
        monkeypatch.setattr(server, "NAV", server.Navigator())
        monkeypatch.setattr(server, "SESSION", server.Session())
        return server.api_open({"form": {"dsn": "X"}, "catalog": ""}), opened

    return start


def entry(catalog: str, schema: str, name: str) -> dict[str, str]:
    return {"catalog": catalog, "schema": schema, "name": name}


MIXED = [("Shop", "app", "Orders", "TABLE"), ("Shop", "hr", "Staff", "TABLE"), ("Zoo", "app", "Lions", "TABLE"), ("Zoo", None, "Loose", "TABLE")]


def test_schemas_are_those_of_the_chosen_catalog(lookups) -> None:
    driver = Driver("Shop", {"catalogs": [("Shop",), ("Zoo",)], "tables": MIXED})
    lookups(driver)
    assert server.api_schemas({"catalog": "Shop"}) == {"schemas": ["app", "hr"], "none": False}
    assert driver.calls == [("tables", {"catalog": "Shop", "schema": "%", "table": "%"})]
    assert server.api_schemas({"catalog": "%"}) == {"schemas": ["app", "hr"], "none": True}


def test_percent_means_all_at_each_level_and_reaches_the_driver(lookups) -> None:
    driver = Driver("Shop", {"catalogs": [("Shop",), ("Zoo",)], "tables": MIXED})
    lookups(driver)

    def names(catalog: str, schema: str) -> list[str]:
        return [t["name"] for t in server.api_objects({"catalog": catalog, "schema": schema})["tables"]]

    assert names("Shop", "%") == ["Orders", "Staff"]
    assert names("%", "app") == ["Lions", "Orders"]
    assert names("%", "%") == ["Lions", "Loose", "Orders", "Staff"]
    assert driver.calls[-1] == ("tables", {"catalog": "%", "schema": "%", "table": "%"})


def test_without_catalogs_schema_names_are_asked_for_alone(lookups) -> None:
    driver = Driver("", {"schemas": [(None, "HR", None, None), (None, "SYS", None, None)]})
    lookups(driver)
    assert server.api_schemas({"catalog": ""})["schemas"] == ["HR", "SYS"]
    assert driver.calls == [("tables", {"catalog": "", "schema": "%", "table": ""})]


def test_connecting_reads_catalogs_and_nothing_below_them(lookups) -> None:
    driver = Driver("Shop", {"catalogs": [("Zoo",), ("Shop",)]})
    info, _ = lookups(driver)
    assert (info["catalogs"], info["home"]) == (["Shop", "Zoo"], "Shop")
    assert driver.calls == []


def test_objects_are_read_for_one_schema_and_split_by_kind(lookups) -> None:
    rows = [("Shop", "app  ", "Orders", "TABLE"), ("Shop", "app", "Recent", "VIEW"), ("Shop", "app", "Internal", "SYSTEM TABLE"),
            ("Shop", "other", "Elsewhere", "TABLE"), ("Zoo", "app", "Lions", "TABLE")]
    driver = Driver("Shop", {"tables": rows})
    lookups(driver)
    found = server.api_objects({"catalog": "Shop", "schema": "app"})
    assert found == {"tables": [entry("Shop", "app", "Orders")], "views": [entry("Shop", "app", "Recent")], "hidden": 1}
    assert driver.calls == [("tables", {"catalog": "Shop", "schema": "app"})]


def test_names_are_escaped_as_patterns_and_retried_for_a_literal_driver(lookups) -> None:
    driver = Driver("", {"tables": [(None, "my_app", "T", "TABLE")]}, literal=True)
    lookups(driver)
    assert server.api_objects({"catalog": "", "schema": "my_app"})["tables"] == [entry("", "my_app", "T")]
    assert [names["schema"] for _, names in driver.calls] == ["my\\_app", "my_app"]


def test_an_engine_without_schemas_lists_its_tables_under_none(lookups) -> None:
    driver = Driver("main", {"tables": [("main", None, "Track", "TABLE")]})
    lookups(driver)
    assert server.api_schemas({"catalog": "main"}) == {"schemas": [], "none": True}
    assert server.api_objects({"catalog": "main", "schema": ""})["tables"] == [entry("main", "", "Track")]


def test_procedures_are_listed_once_per_name(lookups) -> None:
    rows = [("Shop", "app", "f", 1, -1, -1, None, 2), ("Shop", "app", "f", 2, -1, -1, None, 2), ("Shop", "app", "p", 0, -1, -1, None, 1)]
    lookups(Driver("Shop", {"procedures": rows}))
    listed = server.api_objects({"catalog": "Shop", "schema": "app", "procedures": True})["procedures"]
    assert listed == [entry("Shop", "app", "f"), entry("Shop", "app", "p")]


def test_one_failed_catalog_call_does_not_hide_the_others(lookups) -> None:
    column = ("Shop", "app", "a b", "Id", 4, "INT", 10, 4, 0, 10, 0, None, None, 4, None, None, 1)
    lookups(Driver("Shop", {"columns": [column], "primaryKeys": server.pyodbc.ProgrammingError("42000", "syntax")}))
    result = server.api_object({"catalog": "Shop", "schema": "app", "name": "a b"})
    assert [r["Column"] for r in result["structure"]["rows"]] == ["Id"]
    assert "42000" in result["primaryKeys"]["error"]


def test_each_catalog_has_its_own_connection_and_only_a_few_stay_open(lookups) -> None:
    _, opened = lookups(Driver("Shop", {"catalogs": [("Shop",)]}))
    for n in range(7):
        assert server.api_schemas({"catalog": f"c{n}"}) == {"schemas": ["own"], "none": False}
    assert len(opened) == 8
    assert [d._catalog for d in opened if d.closed] == ["c0", "c1"]
    server.NAV.close()
    assert all(d.closed for d in opened)


def test_browsing_before_connecting_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "NAV", server.Navigator())
    with pytest.raises(server.ApiError, match="Connect first"):
        server.api_schemas({"catalog": ""})
    with pytest.raises(server.ApiError, match="Connect first"):
        server.api_connect({"fromLookup": True})


def test_every_dialect_offered_is_one_the_connector_and_sqlglot_know() -> None:
    from auto_ontology.connectors.odbc import _DBMS_DIALECTS

    offered = {d["name"]: d for d in server.dialects()}
    for name in offered:
        server.sqlglot.parse_one("SELECT 1", read=name)
    assert {name for name, d in offered.items() if d["inferred"]} == {dialect for _, dialect in _DBMS_DIALECTS}
    assert not server._NOT_SQL & set(offered)
