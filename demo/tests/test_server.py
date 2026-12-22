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
