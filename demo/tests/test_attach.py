"""Publishing another database's tables from Virtuoso: attaching them, and taking only our own away again."""

from __future__ import annotations

import re

import pytest
from rdflib import Graph, Namespace

from test_selection import choose, rows  # noqa: F401 - rows is a fixture
from test_server import SHOP, server, shop  # noqa: F401 - shop is a fixture

import attach  # noqa: E402
import edits  # noqa: E402
import linkeddata  # noqa: E402

RR = Namespace("http://www.w3.org/ns/r2rml#")
frame = server.pd.DataFrame


class Virtuoso:
    """Stands in for the server: its data sources, attached and own tables, foreign keys, and this demo's register."""

    def __init__(self, *, dsns=("Far",), attached=None, own=(), refuses="", mappings=()) -> None:
        self.db, self.dsns, self.refuses, self.mappings, self.ran = self, dsns, refuses, list(mappings), []
        self.known = {d for d, *_ in (attached or {}).values()}
        self.attached, self.own = dict(attached or {}), set(own)  # local name: (dsn, remote name, columns)
        self.makes = ["id", "name"]
        self.foreign: list[tuple[str, str, str]] = []
        self.register: list[tuple[str, str]] = []

    def scalar(self, sql: str, params=None):
        out = self.execute(sql, params)
        return out.iloc[0, 0] if len(out) else None

    def clear(self, graph: str) -> None:
        assert graph == attach.REGISTRY
        self.register = []

    def load(self, turtle: str, graph: str) -> None:
        assert graph == attach.REGISTRY
        kind, name = re.fullmatch(r'<\S+> <\S+:(\w+)> "(.+)" \.', turtle).groups()
        if (kind, name) not in self.register:
            self.register.append((kind, name))

    def execute(self, sql: str, params=None):
        self.ran.append(sql)
        first = (params or [""])[0]
        if "vd_remote_data_source" in sql:
            if self.refuses == "login":
                raise linkeddata.LinkedDataError("wrong password")
            self.known.add(re.search(r"\('([^']+)'", sql)[1])
        elif sql.startswith("DELETE FROM DB.DBA.SYS_DATA_SOURCE"):
            self.known.discard(sql.split("'")[1])
        elif "SYS_DATA_SOURCE" in sql:
            return frame([[d] for d in self.known])
        elif "length(sql_data_sources" in sql:
            return frame([[len(self.dsns)]])
        elif "sql_data_sources" in sql:
            return frame([[self.dsns[int(re.search(r"\), (\d+)\)", sql)[1])]]])
        elif sql.startswith("SELECT RT_NAME"):
            return frame([[n, far] for n, (d, far, _) in self.attached.items() if d == sql.split("'")[1]])
        elif "WHERE RT_NAME" in sql:
            return frame([[int(first in self.attached)]])
        elif "WHERE RT_DSN" in sql:
            return frame([[sum(d == sql.split("'")[1] for d, *_ in self.attached.values())]])
        elif "SYS_COLS" in sql:
            return frame([[c] for c in self.attached[first][2]])
        elif "KEY_TABLE" in sql:
            return frame([[int(first in self.attached or first in self.own)]])
        elif "SYS_FOREIGN_KEYS" in sql:
            return frame(self.foreign)
        elif "DROP CONSTRAINT" in sql:
            table, key = re.search(r'ALTER TABLE (\S+) DROP CONSTRAINT "(\w+)"', sql).groups()
            self.foreign.remove(next(f for f in self.foreign if f[0] == table.replace('"', "") and f[1] == key))
        elif sql.startswith("ATTACH TABLE"):
            far, local, dsn = re.search(r"ATTACH TABLE (\S+).* AS (\S+) FROM '([^']+)'", sql).groups()
            if self.refuses and self.refuses in far:
                raise linkeddata.LinkedDataError("no permission")
            self.attached[local.replace('"', "")] = (dsn, far.replace('"', ""), self.makes)
        elif sql.startswith("DROP TABLE"):
            name = sql.split(" ", 2)[2].replace('"', "")
            assert not any(parent == name for _, _, parent in self.foreign), "another table refers to it"
            del self.attached[name]
        elif attach.REGISTRY in sql:
            return frame([[n] for k, n in self.register if f":{k}>" in sql])
        elif "r2rml#tableName" in sql:
            return frame([[m] for m in self.mappings])
        elif "terms/creator" in sql:  # nothing is published yet
            return frame([[0]])
        else:
            raise AssertionError(f"not expected: {sql}")
        return frame()


def tables(*names: str) -> list[attach.Table]:
    return [attach.Table(f'"app"."{n}"', ["app", n], ["id"], ["id", "name"]) for n in names]


def look(remote: Virtuoso, *names: str) -> attach.Source:
    return attach.look(remote, "Far", tables(*names), "app")


# --- looking ------------------------------------------------------------------------------------------------


def test_looking_changes_nothing_and_says_what_the_names_will_be() -> None:
    remote = Virtuoso()
    source = look(remote, "orders")
    assert (source.visible, source.known, source.ready, source.tables[0].name) == (True, False, False, "far.app.orders")
    assert all(s.startswith("SELECT") for s in remote.ran) and not remote.register


def test_a_dsn_virtuoso_does_not_have_is_said_before_anything_is_tried() -> None:
    remote = Virtuoso(dsns=("Other",))
    source = look(remote, "orders")
    assert not source.visible
    with pytest.raises(linkeddata.LinkedDataError, match="no DSN called Far"):
        attach.attach(remote, source)


@pytest.mark.parametrize("far", ["app.orders", "orders", "APP.ORDERS", "db.app.orders"])
def test_a_table_attached_before_is_used_by_whatever_name_it_has(far: str) -> None:
    remote = Virtuoso(attached={"mine.far.Orders": ("Far", far, ["ID", "Name", "extra"])})
    source = look(remote, "orders")
    assert source.ready and source.tables[0].name == "mine.far.Orders"


@pytest.mark.parametrize("entry", [("Far", "other.orders", ["id", "name"]), ("Far", "app.orders", ["id"]), ("Else", "app.orders", ["id", "name"])])
def test_another_schemas_an_older_or_another_sources_table_is_not(entry: tuple) -> None:
    assert not look(Virtuoso(attached={"mine.far.orders": entry}), "orders").ready


def test_a_name_in_use_is_not_taken() -> None:
    assert look(Virtuoso(own={"far.app.orders"}), "orders", "items").tables[0].name == "aodemo_far.app.orders"


# --- attaching ----------------------------------------------------------------------------------------------


def test_attaching_goes_in_parts_and_keeps_a_register() -> None:
    remote = Virtuoso()
    first = attach.attach(remote, look(remote, "a", "b", "c"), "u", "secret", most=2)
    assert not first["ready"] and not first["failed"] and len(remote.attached) == 2
    second = attach.attach(remote, look(remote, "a", "b", "c"), "u", "secret", most=2)
    assert second["ready"] and "1 attached, 2 were already" in second["steps"][-1]["detail"]
    assert [n for k, n in remote.register if k == "table"] == ["far.app.a", "far.app.b", "far.app.c"]
    assert sum("vd_remote_data_source" in s for s in remote.ran) == 1
    assert not any("secret" in s for s in [*remote.ran, str(first), str(second)])


def test_a_login_that_is_refused_leaves_nothing() -> None:
    remote = Virtuoso(refuses="login")
    done = attach.attach(remote, look(remote, "a"))
    assert done["failed"] == ["wrong password"] and not remote.register and not remote.attached


def test_a_table_that_cannot_be_attached_does_not_stop_the_others_or_stay_in_the_register() -> None:
    remote = Virtuoso(refuses="bad")
    done = attach.attach(remote, look(remote, "a", "bad", "c"))
    assert not done["ready"] and done["failed"] == ["bad: no permission"]
    assert set(remote.attached) == {"far.app.a", "far.app.c"} == set(attach.ours(remote))


# --- detaching ----------------------------------------------------------------------------------------------


def published(remote: Virtuoso, *names: str) -> None:
    attach.attach(remote, look(remote, *names))


def test_detaching_takes_our_own_tables_their_constraints_and_the_login() -> None:
    remote = Virtuoso(attached={"mine.x.y": ("Else", "app.y", ["id"])})
    published(remote, "a", "b")
    remote.foreign = [("far.app.a", "a_b", "far.app.b"), ("mine.x.y", "theirs", "mine.x.z")]
    done = attach.detach(remote)
    assert done["detached"] and "Far" in done["steps"][1]["detail"]
    assert set(remote.attached) == {"mine.x.y"} and remote.known == {"Else"} and not remote.register
    assert remote.foreign == [("mine.x.y", "theirs", "mine.x.z")]


def test_a_table_that_someone_elses_refers_to_can_still_be_detached() -> None:
    remote = Virtuoso(attached={"mine.far.z": ("Far", "app.z", ["id"])}, own={"Shop.app.local"})
    published(remote, "a")
    remote.foreign = [("mine.far.z", "z_a", "far.app.a"), ("mine.far.z", "other", "mine.far.y")]
    assert attach.detach(remote)["detached"] and set(remote.attached) == {"mine.far.z"} and remote.foreign == [("mine.far.z", "other", "mine.far.y")]


def test_a_login_and_tables_that_were_there_before_stay() -> None:
    remote = Virtuoso(attached={"mine.far.a": ("Far", "app.a", ["id", "name"])})
    published(remote, "a", "b")
    attach.detach(remote)
    assert set(remote.attached) == {"mine.far.a"} and remote.known == {"Far"}


@pytest.mark.parametrize("mapping", ["far.app.a", 'SELECT * FROM "far"."app"."a" WHERE id > 1'])
def test_tables_that_published_views_read_are_not_detached(mapping: str) -> None:
    remote = Virtuoso()
    published(remote, "a", "b")
    remote.mappings = [mapping]
    done = attach.detach(remote)
    assert not done["detached"] and "1 still used" in done["steps"][0]["detail"]
    assert set(remote.attached) == {"far.app.a"} == set(attach.ours(remote)) and remote.known == {"Far"}
    remote.mappings = []
    assert attach.detach(remote)["detached"] and not remote.attached


def test_a_table_of_virtuosos_own_that_took_the_name_is_never_dropped() -> None:
    remote = Virtuoso()
    published(remote, "a")
    del remote.attached["far.app.a"]
    remote.own.add("far.app.a")
    assert attach.detach(remote)["detached"] and not any(s.startswith("DROP") for s in remote.ran)


# --- the mapping --------------------------------------------------------------------------------------------


def test_a_mapping_is_put_in_virtuosos_names_in_tables_and_queries() -> None:
    text = f"""@prefix rr: <{RR}> . @prefix x: <http://x/> .
x:one rr:logicalTable x:t1 . x:t1 rr:tableName "`app`.`Orders`" .
x:two rr:logicalTable x:t2 . x:t2 rr:sqlQuery "WITH big AS (SELECT * FROM app.Orders o WHERE o.total > 5) SELECT b.id FROM big b JOIN app.items i ON i.id = b.id" ."""
    names = {'"app"."orders"': "far.app.orders", '"app"."items"': "far.app.items"}
    graph = Graph().parse(data=edits.retarget(text, names, "mysql"), format="turtle")
    assert [str(o) for o in graph.objects(None, RR.tableName)] == ["far.app.orders"]
    query = str(next(graph.objects(None, RR.sqlQuery)))
    assert "FROM far.app.orders AS o" in query and "JOIN far.app.items AS i" in query and "FROM big AS b" in query


def test_a_table_the_mapping_reads_that_is_not_attached_is_named() -> None:
    with pytest.raises(edits.EditError, match="app.secret"):
        edits.retarget(f'<http://x/t> <{RR.tableName}> "app.secret" .', {"app.orders": "far.app.orders"}, "postgres")


# --- tables that are not safe to publish --------------------------------------------------------------------


class Sizes:
    """A server with what it has recorded of its attached tables, and what counting one says."""

    def __init__(self, recorded: dict, counts: dict | None = None) -> None:
        self.db, self.recorded, self.counts, self.asked = self, recorded, counts or {}, []

    def execute(self, sql: str, params=None, timeout_s=None):
        if "SYS_REMOTE_TABLE" in sql:
            return frame(list(self.recorded.items()), columns=["n", "r"])
        self.asked.append((sql, timeout_s))
        found = self.counts[sql.split(" FROM ")[1].replace('"', "")]
        if isinstance(found, Exception):
            raise found
        return frame([[found]])


@pytest.mark.parametrize(("size", "refused"), [(0, True), (1, True), (2, False), (28, False)])
def test_an_attached_table_virtuoso_takes_to_be_empty_is_refused(size: int, refused: bool) -> None:
    remote = Sizes({"far.app.A": size, "far.app.big": 500, "far.app.other": 0})
    assert linkeddata.nearly_empty(remote, ['"far"."app"."a"', "far.app.big", "Demo.demo.Orders"]) == (["far.app.A"] if refused else [])
    assert not remote.asked


def test_a_table_of_no_recorded_size_is_counted_as_virtuoso_would() -> None:
    remote = Sizes({"far.app.none": None, "far.app.some": None, "far.app.slow": None, "far.app.known": 9}, {"far.app.none": 0, "far.app.some": 7, "far.app.slow": TimeoutError()})
    assert linkeddata.nearly_empty(remote, ["far.app.none", "far.app.some", "far.app.slow", "far.app.known"]) == ["far.app.none"]
    assert len(remote.asked) == 3 and all(t for _, t in remote.asked)


def test_the_refusal_names_the_tables_and_the_reason() -> None:
    remote = Sizes({f"far.app.t{n}": 0 for n in range(7)})
    with pytest.raises(linkeddata.LinkedDataError, match=r"far\.app\.t0.* and 2 more to have no rows.*stop the whole server"):
        linkeddata.refuse_nearly_empty(remote, [f"far.app.t{n}" for n in range(7)])


def test_a_table_that_became_empty_after_the_review_is_not_published(monkeypatch: pytest.MonkeyPatch, shop) -> None:  # noqa: F811
    remote = Sizes({"far.app.a": 0})
    remote.close = lambda: None
    shop.cache["plan"] = type("Plan", (), {"names": linkeddata.Names("http://localhost:8890/x/"), "tables": ["far.app.a"]})()
    monkeypatch.setattr(server, "_publisher", lambda _: remote)
    for name in ("publish", "replace"):
        monkeypatch.setattr(linkeddata, name, lambda *_, **__: pytest.fail("published"))
    with pytest.raises(server.ApiError, match="Not published"):
        server.api_views_publish({"base": "http://localhost:8890/x/"})


# --- choosing the server ------------------------------------------------------------------------------------


@pytest.fixture
def elsewhere(rows, shop, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    """The shop in PostgreSQL, two of its tables drafted, and a Virtuoso server to publish them from."""
    remote = Virtuoso()
    remote.makes, remote.dbms_name = [c for cs in SHOP.values() for c, _ in cs], "OpenLink Virtuoso"
    remote._getinfo, remote.close = lambda _: 4, lambda: None
    monkeypatch.setattr(shop.db, "_is_standin", lambda *_: False, raising=False)
    monkeypatch.setattr(server, "_publisher", lambda _: remote)
    monkeypatch.setattr(linkeddata, "home", lambda _: "http://localhost:8890/")
    shop.form = {"kind": "dsn", "dsn": "Far", "user": "u", "password": "secret"}
    choose(["Orders", "Customers"])
    server.api_ontology({})
    return shop, remote


FORM = {"dsn": "V", "user": "dba", "password": "hidden", "useStored": False, "driver": "/tmp/evil"}


def test_a_server_is_chosen_the_tables_attached_and_the_mapping_reads_them_there(elsewhere, monkeypatch: pytest.MonkeyPatch) -> None:
    session, remote = elsewhere
    seen = server.api_target({"form": FORM})
    assert (seen["dsn"], seen["source"], seen["ready"], seen["login"]) == ("V", "Far", False, "u")
    assert seen["ontology"]["base"] == "http://localhost:8890/app-rdf/"
    assert "secret" not in str(seen) and "hidden" not in str(seen) and "driver" not in session.target
    with pytest.raises(server.ApiError, match="Attach them first"):
        server.api_views_plan({})

    done = server.api_target_attach({"most": 1})
    assert not done["ready"] and server.api_target_attach({"most": 1})["ready"]
    given = {}

    def prepare(_, **what):
        given.update(what)
        raise linkeddata.LinkedDataError("far enough")

    monkeypatch.setattr(linkeddata, "prepare", prepare)
    with pytest.raises(server.ApiError, match="far enough"):
        server.api_views_plan({})
    assert sorted(t.replace('"', "") for t in given["tables"]) == ["far.app.Customers", "far.app.Orders"]
    assert all("far" in str(o) for o in Graph().parse(data=given["mapping_ttl"], format="turtle").objects(None, RR.tableName))
    assert "far" not in server.api_ontology({})["r2rml"]["turtle"].split("logicalTable", 1)[1][:200], "the mapping to download is still the source's"
    assert server.api_target_detach({})["detached"] and not remote.attached


def test_a_server_that_is_not_virtuoso_is_refused_and_forgotten(elsewhere) -> None:
    session, remote = elsewhere
    remote.dbms_name = "SQLite"
    with pytest.raises(server.ApiError, match="this is SQLite"):
        server.api_target({"form": FORM})
    assert session.target == {}


def test_a_virtuoso_source_needs_no_other_server(elsewhere) -> None:
    session, _ = elsewhere
    session.db.dbms_name = "OpenLink Virtuoso"
    with pytest.raises(server.ApiError, match="Virtuoso itself"):
        server.api_target({"form": FORM})


def test_only_a_dsn_can_be_reached_from_another_machine(elsewhere) -> None:
    session, _ = elsewhere
    session.form = {"kind": "driver", "driver": "x"}
    with pytest.raises(server.ApiError, match="by a DSN"):
        server.api_target({"form": FORM})


def test_the_stored_credential_is_not_passed_on(elsewhere) -> None:
    session, remote = elsewhere
    session.form["useStored"] = True
    server.api_target({"form": FORM})
    with pytest.raises(server.ApiError, match="not passed on"):
        server.api_target_attach({})
    assert not remote.attached and not remote.known
