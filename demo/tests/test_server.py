"""The demo's connections against the connector's real policy checks; nothing here reaches a database."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from rdflib import OWL, RDF, Graph, Namespace
from rdflib.compare import isomorphic

DEMO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEMO))

import r2rml  # noqa: E402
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


@pytest.mark.parametrize(("opened_with", "chosen", "asked_for"), [("", "main", None), ("", "other", "other"), ("main", "main", "main")])
def test_ingestion_does_not_ask_for_the_catalog_a_source_opens_in(lookups, monkeypatch: pytest.MonkeyPatch, opened_with: str, chosen: str, asked_for: str | None) -> None:
    lookups(Driver("main", {"catalogs": [("main",)]}))
    if opened_with:
        monkeypatch.setattr(server, "build_connector", lambda *_, **__: (Driver(opened_with, {"catalogs": [(opened_with,)]}), "odbc://"))
        server.api_open({"form": {"dsn": "X"}, "catalog": opened_with})
    asked = []

    def build(_: dict, *, catalog: str | None, **__: object) -> None:
        asked.append(catalog)
        raise server.ApiError("stop here")

    monkeypatch.setattr(server, "build_connector", build)
    with pytest.raises(server.ApiError, match="stop here"):
        server.api_connect({"fromLookup": True, "catalog": chosen})
    assert asked == [asked_for]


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


# ----------------------------------------------------------------------
# The RDF ontology and its R2RML mapping
# ----------------------------------------------------------------------

RR = Namespace("http://www.w3.org/ns/r2rml#")
SHOP = {
    "Customers": [("CustomerID", "varchar"), ("CompanyName", "varchar"), ("CountryCode", "varchar")],
    "Countries": [("Name", "varchar"), ("Code", "varchar")],
    "Orders": [("OrderID", "int identity"), ("CustomerID", "varchar"), ("OrderDate", "datetime")],
    "Order_Details": [("OrderID", "integer"), ("LineNo", "integer"), ("Quantity", "smallint")],
    "Shipments": [("ShipmentID", "integer"), ("OrderID", "integer"), ("LineNo", "integer"), ("Photo", "blob")],
    "OrderTotals": [("Total", "decimal")],
}
SHOP_KEYS = {"Customers": ["CustomerID"], "Countries": ["Name"], "Orders": ["OrderID"], "Order_Details": ["OrderID", "LineNo"], "Shipments": ["ShipmentID"]}
SHOP_LINKS = [("Orders", "CustomerID", "Customers", "CustomerID"), ("Customers", "CountryCode", "Countries", "Code"), ("Order_Details", "OrderID", "Orders", "OrderID"),
              ("Shipments", "OrderID", "Order_Details", "OrderID"), ("Shipments", "LineNo", "Order_Details", "LineNo")]


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> server.Session:
    """A session holding a small catalog, as ingestion would have read it."""
    frame = server.pd.DataFrame

    class Database:
        database_name, dbms_name, dialect, _catalog, _quote = "shop", "PostgreSQL", "postgres", "", '"'

        def qualify(self, schema: str | None, name: str) -> str:
            return f'"{schema}"."{name}"'

        def _getinfo(self, _: int) -> int:
            return 4  # names keep their case

    session = server.Session()
    session.db, session.meta = Database(), {"catalog": None, "schemas": ["app"]}
    session.data = {
        "tables": frame([("app", t, "view" if t == "OrderTotals" else "base table") for t in SHOP], columns=["table_schema", "table_name", "table_type"]),
        "columns": frame([("app", t, c, kind, None, n) for t, cs in SHOP.items() for n, (c, kind) in enumerate(cs, 1)],
                         columns=["table_schema", "table_name", "column_name", "data_type", "is_nullable", "ordinal_position"]),
        "pks": frame([("app", t, c, n) for t, cs in SHOP_KEYS.items() for n, c in enumerate(cs, 1)], columns=["table_schema", "table_name", "column_name", "ordinal_position"]),
        "fks": frame([("app", t, c, "app", rt, rc) for t, c, rt, rc in SHOP_LINKS],
                     columns=["table_schema", "table_name", "column_name", "referenced_schema", "referenced_table", "referenced_column"]),
    }
    monkeypatch.setattr(server, "SESSION", session)
    return session


def graphs(result: dict) -> tuple[Graph, Graph]:
    return Graph().parse(data=result["owl"]["turtle"]), Graph().parse(data=result["r2rml"]["turtle"])


def joins(mapping: Graph, prop: str) -> set[tuple[str, str]]:
    ont = Namespace("http://example.com/app/ontology#")
    objects = [o for m in mapping.subjects(RR.predicate, ont[prop]) for o in mapping.objects(m, RR.objectMap)]
    assert len(objects) == 1, prop
    return {(str(mapping.value(j, RR.child)), str(mapping.value(j, RR.parent))) for j in mapping.objects(objects[0], RR.joinCondition)}


@pytest.mark.parametrize("converter_fails", [False, True])
def test_the_mapping_uses_only_terms_the_ontology_declares(shop, monkeypatch: pytest.MonkeyPatch, converter_fails: bool) -> None:
    if converter_fails:
        monkeypatch.setattr(server, "ossie_documents", lambda *_: (_ for _ in ()).throw(RecursionError("loop")))
    result = server.api_ontology({})
    assert result["owl"]["derivedFrom"] == ("catalog" if converter_fails else "ossie")
    ontology, mapping = graphs(result)
    used = set(mapping.objects(None, RR["class"])) | set(mapping.objects(None, RR.predicate))
    assert used and used <= set(ontology.subjects(RDF.type, None))
    tables = {str(t) for t in mapping.objects(None, RR.tableName)}
    assert tables == {f"app.{t}" for t in SHOP_KEYS}
    assert result["r2rml"]["skipped"] == [{"table": "app.OrderTotals", "reason": "no primary key to name its rows by"}]


def test_a_table_the_converter_cannot_take_is_in_both_documents(shop) -> None:
    ontology, mapping = graphs(server.api_ontology({}))
    ont = Namespace("http://example.com/app/ontology#")
    assert (ont.OrderDetails, RDF.type, OWL.Class) in ontology
    assert "http://example.com/app/OrderDetails/{OrderID}/{LineNo}#this" in {str(t) for t in mapping.objects(None, RR.template)}


def test_the_ontology_is_told_in_a_few_words(shop) -> None:
    said = {t["term"]: t for t in server.api_ontology({})["things"]}
    assert said["Orders"]["links"] == [{"name": "customers", "to": "Customers"}] and "order_date" in said["Orders"]["values"]
    assert said["OrderDetails"]["named"] and not said["OrderTotals"]["named"]


def test_shared_terms_are_in_the_mapping_or_left_to_the_rules(shop, monkeypatch: pytest.MonkeyPatch) -> None:
    text = b"@prefix owl: <http://www.w3.org/2002/07/owl#> . <http://voc.example/ns#Order> a owl:Class ."
    monkeypatch.setattr(server, "ONTOLOGIES", {"v": server.ontologies.load("http://voc.example/ns", lambda url: (text, "text/turtle", url))})
    order = {"Orders": [{"iri": "http://voc.example/ns#Order", "relation": "kind"}]}
    for infer in (False, True):
        result = server.api_reuse_apply({"choices": order, "infer": infer})
        assert ("voc.example" in result["r2rml"]["turtle"]) is not infer
        assert "rdfs:subClassOf <http://voc.example/ns#Order>" in result["links"]["turtle"] and result["rules"]["count"] == 1
    assert server.api_reuse({"remove": "v"})["chosen"] == {}
    assert "links" not in server.api_ontology({})


def test_links_join_on_the_foreign_keys_columns(shop) -> None:
    _, mapping = graphs(server.api_ontology({}))
    assert joins(mapping, "Orders_customers") == {("CustomerID", "CustomerID")}
    assert joins(mapping, "Customers_countries") == {("CountryCode", "Code")}  # not Countries' primary key
    assert joins(mapping, "Shipments_order_details") == {("OrderID", "OrderID"), ("LineNo", "LineNo")}  # one key of two columns


def test_query_binding_says_the_same_as_table_binding(shop) -> None:
    result = server.api_ontology({})["r2rml"]
    tables, queries = (Graph().parse(data=result[k]) for k in ("turtle", "queryTurtle"))
    sources = {str(q) for q in queries.objects(None, RR.sqlQuery)}
    assert len(sources) == len(SHOP_KEYS) and not list(queries.objects(None, RR.tableName))
    tables.remove((None, RR.tableName, None))
    queries.remove((None, RR.sqlQuery, None))
    tables.remove((None, RDF.type, RR.BaseTableOrView))
    queries.remove((None, RDF.type, RR.R2RMLView))
    assert isomorphic(tables, queries)


def test_each_query_selects_every_column_the_mapping_reads_from_it(shop) -> None:
    mapping = Graph().parse(data=server.api_ontology({})["r2rml"]["queryTurtle"])
    selected, needed = {}, {}
    for m in mapping.subjects(RDF.type, RR.TriplesMap):
        query = str(mapping.value(mapping.value(m, RR.logicalTable), RR.sqlQuery))
        assert ";" not in query and server.is_read_only(query, "postgres")[0]
        names = [c.name for c in server.sqlglot.parse_one(query, read="postgres").expressions]
        assert len(names) == len(set(names))
        selected[m] = set(names)
        template = str(mapping.value(mapping.value(m, RR.subjectMap), RR.template))
        needed.setdefault(m, set()).update(re.findall(r"{(\w+)}", template))
        for o in (o for p in mapping.objects(m, RR.predicateObjectMap) for o in mapping.objects(p, RR.objectMap)):
            needed[m] |= {str(c) for c in mapping.objects(o, RR.column)}
            for join in mapping.objects(o, RR.joinCondition):
                needed[m].add(str(mapping.value(join, RR.child)))
                needed.setdefault(mapping.value(o, RR.parentTriplesMap), set()).add(str(mapping.value(join, RR.parent)))
    assert len(selected) == len(SHOP_KEYS) and selected == needed


def test_queries_quote_as_the_engine_does_and_the_mapping_as_r2rml_does() -> None:
    entry = r2rml.ClassMap("T", "northwind.`order details`", ["Order ID"], [("T_x", "a\\b", "xsd:string"), ("T_y", 'say """hi', "xsd:string")])
    mapping = Graph().parse(data=r2rml.turtle([entry], "http://example.com/", 4, queries=True, quote="`"))
    assert str(next(mapping.objects(None, RR.sqlQuery))).split() == 'SELECT `Order ID`, `a\\b`, `say """hi` FROM northwind.`order details`'.split()
    assert '"Order ID"' in str(next(mapping.objects(None, RR.template)))


def test_a_column_only_another_table_refers_to_is_still_selected() -> None:
    country = r2rml.ClassMap("Country", "Countries", ["Name"])
    customer = r2rml.ClassMap("Customer", "Customers", ["ID"], [], [("Customer_country", "Country", [("CountryCode", "Code")])])
    assert r2rml.select(country, [country, customer], '"', 4) == "SELECT Name, Code\nFROM Countries"


def test_columns_without_a_property_are_listed(shop) -> None:
    assert server.api_ontology({})["r2rml"]["columnsLeftOut"] == ["Shipments.Photo (blob)"]


def test_both_documents_move_with_the_base_iri(shop) -> None:
    result = server.api_ontology({"base": "https://data.example.org/shop"})
    assert result["base"] == "https://data.example.org/shop/"
    for text in (result["owl"]["turtle"], result["r2rml"]["turtle"]):
        assert "https://data.example.org/shop/ontology#" in text and "example.com" not in text


@pytest.mark.parametrize("base", ["shop", "ftp://x/", "http://", "http://a b/", 'http://x/">', "javascript:alert(1)", "http://x/<y>"])
def test_a_bad_base_iri_is_refused(shop, base: str) -> None:
    with pytest.raises(server.ApiError, match="base IRI"):
        server.api_ontology({"base": base})


@pytest.mark.parametrize(
    ("name", "identifier_case", "expected"),
    [("OrderID", 4, "OrderID"), ("OrderID", 2, '"OrderID"'), ("ORDER_ID", 1, "ORDER_ID"), ("order", 4, '"order"'), ("Unit Price", 4, '"Unit Price"'), ('a"b', 4, '"a""b"')],
)
def test_column_names_are_quoted_only_when_needed(name: str, identifier_case: int, expected: str) -> None:
    assert r2rml.column_name(name, identifier_case) == expected


@pytest.mark.parametrize(
    ("qualified", "quote", "expected"),
    [('"Demo"."demo"."Orders"', '"', "Demo.demo.Orders"), ('"stores":"informix"."customer"', '"', "stores:informix.customer"), ("`northwind`.`order details`", "`", "northwind.`order details`"), ("t", " ", "t")],
)
def test_table_names_keep_quotes_only_where_needed(qualified: str, quote: str, expected: str) -> None:
    assert r2rml.table_name(qualified, quote, 4) == expected


def test_awkward_column_names_survive_in_templates_and_turtle() -> None:
    text = r2rml.turtle([r2rml.ClassMap("T", '"s"."t"', ["a{b}"], [("T_x", 'say "hi"', "xsd:string")])], "http://example.com/")
    mapping = Graph().parse(data=text)
    assert str(next(mapping.objects(None, RR.template))) == 'http://example.com/T/{"a\\{b\\}"}#this'
    assert str(next(mapping.objects(None, RR.column))) == '"say ""hi"""'


@pytest.mark.parametrize("name", ["shop", "Größe: a #1 'shop'", "a long name " * 12])
def test_every_ossie_document_says_what_it_is(shop, name: str) -> None:
    shop.db.database_name = name
    made = server.ossie_documents(shop.db, shop.data)
    documents = {k: server.yaml.safe_load(made[k]) for k in ("ontology", "semanticModel", "mapping")}
    assert all(d["description"] for d in documents.values())
    model = documents["semanticModel"]
    assert list(model)[:3] == ["version", "name", "description"]
    assert model["name"].strip() == name.strip() and name.strip() in model["description"] and model["datasets"]


def test_a_description_the_converter_gives_is_kept() -> None:
    text = "name: x\ndescription: its own\ndatasets: []\n"
    assert server._described(text, "x") == text


def test_the_described_semantic_model_can_be_read_back(shop) -> None:
    from ossie_nvidia_auto_ontology import convert_ossie_to_auto_ontology

    back = server.yaml.safe_load(convert_ossie_to_auto_ontology(server.ossie_documents(shop.db, shop.data)["semanticModel"]))
    assert {t["name"] for d in back["data_layer"]["databases"] for s in d["schemas"] for t in s["tables"]} >= {"Customers", "Orders"}
