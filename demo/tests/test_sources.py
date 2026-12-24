"""Sources whose catalog has to be asked for differently, and names that mean something else to Virtuoso."""

from __future__ import annotations

import sqlite3

import pytest

from test_server import server

import r2rml  # noqa: E402
import sources  # noqa: E402

pyodbc = server.pyodbc


class Source:
    """A connector's catalog calls, noting each, with a SQLite database behind its SQL."""

    _search_escape, _has_schemas = "\\", True

    def __init__(self, dbms: str, catalog: str = "", schemas: tuple = (), fails: str = "") -> None:
        self.dbms_name, self._catalog, self.schemas, self.fails, self.asked = dbms, catalog, schemas, fails, []
        self.data = sqlite3.connect(":memory:")

    def _pattern(self, value: str) -> str:
        return value.replace("_", "\\_")

    def _catalog_rows(self, function: str, *, probe: bool = False, **names):
        self.asked.append((function, names))
        if self.fails and function == "columns":
            raise pyodbc.Error(self.fails, "the driver's fault")
        if names.get("table") == "" and names.get("schema") == "%":
            return [(None, s, None, None) for s in self.schemas]
        return [(None, names.get("schema"), "T", "TABLE")]

    def execute(self, sql: str):
        return server.pd.DataFrame(self.data.execute(sql).fetchall())


def test_a_source_without_catalogs_is_asked_for_the_chosen_schemas_only() -> None:
    db = sources.adapt(Source("Oracle", schemas=("HR", "SYS")), ["HR", "OE_1"])
    for function in ("tables", "columns"):
        assert [r[1] for r in db._catalog_rows(function)] == ["HR", "OE\\_1"]
    assert db.asked == [(f, {"schema": s}) for f in ("tables", "columns") for s in ("HR", "OE\\_1")]


def test_all_schemas_of_oracle_leaves_out_those_it_comes_with() -> None:
    db = sources.adapt(Source("ORACLE", schemas=("HR", "SYS", "XDB", "APEX_180200", "SHOP")))
    assert [r[1] for r in db._catalog_rows("tables", schema="%", table="%")] == ["HR", "SHOP"]
    assert [r[1] for r in db._catalog_rows("tables", probe=True, catalog="", schema="%", table="")] == ["HR", "SYS", "XDB", "APEX_180200", "SHOP"], "the picker still lists them all"


@pytest.mark.parametrize(("db", "names"), [(Source("Oracle"), {"schema": "HR"}), (Source("Oracle"), {"schema": "HR", "table": "T"}), (Source("MySQL", catalog="hr"), {"catalog": "hr"})])
def test_other_calls_are_passed_on_as_they_are(db: Source, names: dict) -> None:
    sources.adapt(db, ["HR"])._catalog_rows("tables", **names)
    assert db.asked == [("tables", names)]


def test_chosen_schemas_are_asked_for_by_name_within_a_catalog_too() -> None:
    db = sources.adapt(Source("Microsoft SQL Server", catalog="shop"), ["dbo"])
    db._catalog_rows("columns", catalog="shop")
    assert db.asked == [("columns", {"catalog": "shop", "schema": "dbo"})]
    everything = Source("Microsoft SQL Server", catalog="shop")
    sources.adapt(everything)._catalog_rows("columns", catalog="shop")
    assert everything.asked == [("columns", {"catalog": "shop"})]


def test_a_driver_that_takes_patterns_literally_or_finds_nothing_by_schema_is_asked_again() -> None:
    db = Source("X", catalog="shop")
    ask = db._catalog_rows
    db._catalog_rows = lambda function, *, probe=False, **names: ask(function, probe=probe, **names) if names.get("schema") in answers else (ask(function, **names), [])[1]
    answers = {"my_app"}
    assert sources.adapt(db, ["my_app"])._catalog_rows("tables", catalog="shop")[0][1] == "my_app"
    db = Source("X", catalog="shop")
    ask, answers = db._catalog_rows, {None}
    db._catalog_rows = lambda function, *, probe=False, **names: ask(function, probe=probe, **names) if names.get("schema") in answers else []
    assert sources.adapt(db, ["app"])._catalog_rows("tables", catalog="shop") == [(None, None, "T", "TABLE")]


def test_mysql_answers_for_the_keys_of_a_table_its_driver_does_not_quote() -> None:
    db = Source("MySQL", catalog="shop")

    def refuse(function: str, *, probe: bool = False, **names):
        raise pyodbc.Error("42000", "near 'details'")

    asked = []

    def execute(sql: str, given: list):
        asked.append((sql, given))
        return server.pd.DataFrame([["OrderID", 1], ["ProductID", 2]] if "PRIMARY" in sql else [["shop", "orders", "OrderID", "shop", "order details", "OrderID", 1, "fk1"]])

    db._catalog_rows, db.execute = refuse, execute
    sources.adapt(db)
    assert [r[2:5] for r in db._catalog_rows("primaryKeys", catalog="shop", table="order details")] == [("order details", "OrderID", 1), ("order details", "ProductID", 2)]
    (link,) = db._catalog_rows("foreignKeys", foreignCatalog="shop", foreignTable="order details", foreignSchema=None)
    assert (link[2], link[3], link[6], link[7], link[8], link[11]) == ("orders", "OrderID", "order details", "OrderID", 1, "fk1") and " AND table_name = ?" in asked[-1][0]
    db._catalog_rows("foreignKeys", catalog="shop", table="orders", schema=None)
    assert "referenced_table_name = ?" in asked[-1][0] and asked[-1][1] == ["shop", "orders"]


def test_mysql_fills_in_the_columns_its_driver_leaves_out() -> None:
    db = Source("MySQL", catalog="shop")
    db.execute = lambda sql, given: server.pd.DataFrame([["t", "id", "int", None, 10, 0, "NO", None, 1], ["order details", "note", "varchar", 40, None, None, "YES", "x", 1]])
    rows = sources.adapt(db)._catalog_rows("columns", catalog="shop")
    assert [r[2] for r in rows] == ["T", "order details"] and (rows[1][3], rows[1][5], rows[1][6], rows[1][10], rows[1][16]) == ("note", "VARCHAR", 40, 1, 1)
    assert [r[2] for r in db._catalog_rows("columns", catalog="shop", table="T")] == ["T"]


def test_postgresqls_view_text_is_put_together_from_pieces() -> None:
    db, asked = Source("PostgreSQL", catalog="shop"), []

    def execute(sql: str, parameters=None, *, timeout_s=None):
        asked.append((sql, timeout_s))
        return server.pd.DataFrame([["public", "v", "SELECT a"], ["public", "v", ", b"], ["app", "w", "SELECT 1"]]) if "pg_views" in sql else "passed on"

    db.execute = execute
    sources.adapt(db)
    for of in ("information_schema.views", '"shop".information_schema.views'):
        found = db.execute(f"SELECT table_schema, table_name, view_definition FROM {of}", timeout_s=30)
        assert found.values.tolist() == [["public", "v", "SELECT a, b"], ["app", "w", "SELECT 1"]] and asked[-1][1] == 30
    assert db.execute("SELECT 1") == "passed on"


@pytest.fixture
def broken() -> Source:
    db = Source("SQLite", catalog="main", fails="HY097")
    db.data.executescript('CREATE TABLE "Order_Details" ("OrderID" INTEGER NOT NULL, "Price" DECIMAL(10,2) DEFAULT 1.5, "Note" VARCHAR(40), "Any"); CREATE TABLE OrderXDetails (a); CREATE VIEW v AS SELECT "Note" FROM "Order_Details";')
    return sources.adapt(db)


def test_sqlite_answers_for_a_driver_that_cannot_list_columns(broken: Source) -> None:
    rows = broken._catalog_rows("columns", catalog="main")
    assert {r[2] for r in rows} == {"Order_Details", "OrderXDetails", "v"}
    mine = [r for r in rows if r[2] == "Order_Details"]
    assert [(r[0], r[1], r[3], r[5], r[10], r[16]) for r in mine] == [("main", None, "OrderID", "INTEGER", 0, 1), ("main", None, "Price", "DECIMAL(10,2)", 1, 2), ("main", None, "Note", "VARCHAR(40)", 1, 3), ("main", None, "Any", "BLOB", 1, 4)]
    assert (mine[1][6], mine[1][8], mine[1][12], mine[2][4]) == (10, 2, "1.5", 12) and all(len(r) == 18 for r in rows)


def test_a_search_pattern_is_kept_to(broken: Source) -> None:
    assert {r[2] for r in broken._catalog_rows("columns", table="Order\\_Details")} == {"Order_Details"}
    assert {r[2] for r in broken._catalog_rows("columns", table="Order_Details")} == {"Order_Details", "OrderXDetails"}
    assert broken._catalog_rows("columns", table="none") == []


@pytest.mark.parametrize(("dbms", "state"), [("SQLite", "08S01"), ("PostgreSQL", "HY097")])
def test_a_lost_connection_or_another_engines_fault_is_still_raised(dbms: str, state: str) -> None:
    with pytest.raises(pyodbc.Error):
        sources.adapt(Source(dbms, catalog="x", fails=state))._catalog_rows("columns")


@pytest.mark.parametrize(("name", "said"), [("returns", '"returns"'), ("Language", '"Language"'), ("sales", "sales"), ("clients", "clients")])
def test_a_table_named_like_a_word_of_virtuosos_sql_is_quoted(name: str, said: str) -> None:
    assert r2rml.table_name(f'"far"."app"."{name}"', '"') == f"far.app.{said}"
