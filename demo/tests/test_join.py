"""The query over several chosen tables, run on a real database (SQLite, through a stand-in for its ODBC driver)."""

from __future__ import annotations

import sqlite3

import pytest

from test_server import server

SQL = """create table A (Id, Name, BId, CId); create table B (Id, Name, DId); create table C (Id, Name); create table D (Id, Name);
create table E (Id, AId); create table F (Id, AId); create table Pair (X, Y); create table UsesPair (Id, X, Y); create table Boss (Id, BossId); create table Alone (Id);
insert into A values (1,'a',1,1),(2,'aa',1,null); insert into B values (1,'b',1); insert into C values (1,'c'); insert into D values (1,'d');
insert into E values (1,1),(2,1),(3,2); insert into F values (1,1),(2,1); insert into Pair values (1,1),(1,2); insert into UsesPair values (1,1,2); insert into Boss values (1,null),(2,1);"""
LINKS = [("A", "BId", "B", "Id", 1, "k1"), ("A", "CId", "C", "Id", 1, "k2"), ("B", "DId", "D", "Id", 1, "k3"), ("E", "AId", "A", "Id", 1, "k4"), ("F", "AId", "A", "Id", 1, "k5"),
         ("UsesPair", "X", "Pair", "X", 1, "k6"), ("UsesPair", "Y", "Pair", "Y", 2, "k6"), ("Boss", "BossId", "Boss", "Id", 1, "k7")]


class Driver:
    dialect, _catalog = "sqlite", ""

    def __init__(self) -> None:
        self.source, self.calls = sqlite3.connect(":memory:"), 0
        self.source.executescript(SQL)

    def _quote_name(self, name: str) -> str:
        return f'"{name}"'

    def qualify(self, _: str | None, name: str) -> str:
        return self._quote_name(name)

    def _pattern(self, value: str) -> str:
        return value

    def _in_scope(self, _: str | None) -> bool:
        return True

    def _catalog_rows(self, function: str, **names: str) -> list[tuple]:
        self.calls += 1
        if function == "columns":
            return [(None, None, names["table"], r[1]) for r in self.source.execute(f'pragma table_info("{names["table"]}")')]
        return [(None, None, p, pc, None, None, c, cc, seq, 0, 0, key) for c, cc, p, pc, seq, key in LINKS if c == names["foreignTable"]]


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch) -> Driver:
    found = Driver()
    monkeypatch.setattr(server.NAV, "dbs", {"": found})
    return found


def join(*tables: str) -> dict:
    return server.api_join({"catalog": "", "tables": [{"schema": "", "name": t} for t in tables]})


def run(driver: Driver, query: str) -> tuple[list[str], list[tuple]]:
    assert server.is_read_only(query, "sqlite") == (True, "")
    cursor = driver.source.execute(query)
    return [d[0] for d in cursor.description], cursor.fetchall()


def test_links_are_followed_through_other_tables_and_rows_without_one_are_kept(driver) -> None:
    (only,) = join("D", "C", "B", "A")["joins"]
    assert only["tables"][0] == "A" and set(only["tables"]) == set("ABCD")
    names, rows = run(driver, only["sql"])
    assert len(rows) == 2 and {"A_Name", "B_Name", "C_Name", "D_Name", "BId"} <= set(names) and len(names) == len(set(names))


def test_two_tables_that_refer_to_the_same_one_do_not_multiply_each_other(driver) -> None:
    result = join("A", "E", "F")
    assert [j["tables"] for j in result["joins"]] == [["E", "A"]] and result["alone"] == ["F"]
    assert len(run(driver, result["joins"][0]["sql"])[1]) == 3


def test_each_linked_group_has_its_own_query(driver) -> None:
    result = join("A", "B", "UsesPair", "Pair", "Alone")
    assert [set(j["tables"]) for j in result["joins"]] == [{"A", "B"}, {"UsesPair", "Pair"}] and result["alone"] == ["Alone"]


def test_a_key_of_two_columns_is_joined_on_both(driver) -> None:
    (only,) = join("UsesPair", "Pair")["joins"]
    assert " AND " in only["sql"] and len(run(driver, only["sql"])[1]) == 1


@pytest.mark.parametrize("tables", [["Boss"], ["Alone", "Boss"], ["A"], []])
def test_there_is_no_query_without_a_link_between_two_tables(driver, tables: list[str]) -> None:
    assert join(*tables) == {"joins": [], "alone": tables, "notLookedAt": 0}


def test_a_large_choice_is_cut_short_and_says_so(driver) -> None:
    result = join(*[f"T{n}" for n in range(25)])
    assert result["notLookedAt"] == 25 - server.JOIN_CAP and driver.calls == server.JOIN_CAP
