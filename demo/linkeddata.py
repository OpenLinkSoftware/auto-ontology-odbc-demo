"""RDF Views on Virtuoso: the demo's R2RML mapping compiled to quad maps, with every IRI made to answer.

Virtuoso does the work. ``R2RML_MAKE_QM_FROM_G`` turns the mapping into quad maps over the tables, so nothing is
copied, and ``R2RML_DEREF_RULES`` makes the virtual directories and rewrite rules that serve the IRIs: RDF to a
client that asks for it, and a 303 to a page about the entity for a browser.

Everything made here is named under one base IRI, so it can be found and removed knowing only that. The graph
that holds the mapping also holds a mark, and only what carries the mark is ever removed.

How text gets through this driver: a bound parameter arrives as NVARCHAR where the procedures want a narrow
string, a long one arrives as a BLOB, and a long result is cut at 2,047 characters. Hence ``Remote``.
"""

from __future__ import annotations

import base64
import hashlib
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

import jobs
import rules as inference

READ_CHUNK = 1200
SEND_CHUNK = 1500
NARROW = "charset_recode(?, '_WIDE_', 'UTF-8')"
MARK = "http://purl.org/dc/terms/creator"
MARKED_BY = "auto-ontology-odbc-demo"
NEEDED = ("DB.DBA.R2RML_MAKE_QM_FROM_G", "DB.DBA.R2RML_DEREF_RULES", "DB.DBA.R2RML_DROP_DEREF_RULES", "DB.DBA.R2RML_REWRITE_ENC")
# Stricter than an IRI has to be: these go into SPARQL and SQL text.
SAFE_IRI = re.compile(r"^https?://[A-Za-z0-9._~:\-]+(/[A-Za-z0-9._~%\-]+)+[/#]?$")


class LinkedDataError(Exception):
    """A problem the page should show as is."""


class Remote:
    """The few ways this module talks to the server, over the connector's own ``execute``."""

    def __init__(self, db: Any) -> None:
        self.db = db

    def scalar(self, sql: str, params: list[Any] | None = None) -> Any:
        frame = self.db.execute(sql, params)
        value = frame.iloc[0, 0] if len(frame) else None
        return value.rstrip("\x00") if isinstance(value, str) else value

    def define(self, sparql: str) -> None:
        """Run a quad map statement. Virtuoso reports each part of one as a row, and a failure is only a row too."""
        cursor = self.db.conn.cursor()
        try:
            cursor.execute("SPARQL " + sparql)
            rows = [[str(v or "").rstrip("\x00") for v in row] for row in cursor.fetchall()] if cursor.description else []
        finally:
            cursor.close()
        errors = [" ".join(row[:2]) for row in rows if re.match(r"(?!00000)[0-9A-Z]{5}$", row[0])]
        if errors:
            raise LinkedDataError("Virtuoso: " + "; ".join(errors)[:500])

    def put(self, name: str, text: str) -> None:
        """Leave *text* in a connection variable, sent in pieces."""
        self.db.execute(f"SELECT connection_set('{name}', '')")
        for i in range(0, len(text), SEND_CHUNK):
            self.db.execute(f"SELECT connection_set('{name}', concat(connection_get('{name}'), {NARROW}))", [text[i : i + SEND_CHUNK]])

    def text(self, expression: str) -> str:
        """The value of a SQL expression, however long."""
        self.db.execute(f"SELECT connection_set('odbcdemo_out', {expression})")
        total = int(self.scalar("SELECT length(connection_get('odbcdemo_out'))") or 0)
        data = b""
        for start in range(0, total, READ_CHUNK):
            piece = self.scalar(f"SELECT encode_base64(subseq(connection_get('odbcdemo_out'), {start}, {min(start + READ_CHUNK, total)}))")
            data += base64.b64decode(re.sub(r"\s+", "", str(piece)))
        return data.decode("utf-8")

    def load(self, turtle: str, graph: str) -> None:
        self.put("odbcdemo_ttl", turtle)
        self.db.execute(f"SELECT DB.DBA.TTLP(connection_get('odbcdemo_ttl'), '{graph}', '{graph}')")

    def triples(self, graph: str) -> int:
        return int(self.scalar(f"SPARQL DEFINE input:storage \"\" SELECT (COUNT(*) AS ?n) FROM <{graph}> WHERE {{ ?s ?p ?o }}") or 0)

    def clear(self, graph: str) -> None:
        self.db.execute(f"SPARQL CLEAR GRAPH <{graph}>")


@dataclass
class Names:
    """What a deployment under *base* is called."""

    base: str

    def __post_init__(self) -> None:
        if not SAFE_IRI.match(self.base) or not self.base.endswith("/"):
            raise LinkedDataError(
                "To publish, the base IRI must be a web address on this server with a folder of its own, such as http://localhost:8890/sales/."
            )

    @property
    def ontology(self) -> str:
        return self.base + "ontology#"

    @property
    def mapping(self) -> str:
        return self.base + "r2rml#"

    @property
    def data(self) -> str:
        return self.base + "data#"

    @property
    def rules(self) -> str:
        """The graph of the SPIN or SHACL rules. A library compiled from SPIN takes this name too."""
        return self.base + "rules#"

    @property
    def rule_set(self) -> str:
        return self.base + "rules"

    def library(self, engine: str) -> str:
        return self.rules if engine == "spin" else self.base + "library"


@dataclass
class Plan:
    names: Names
    ontology_ttl: str
    mapping_ttl: str
    quad_maps: str
    classes: list[str]
    private_tables: list[str]
    tables: list[str] = field(default_factory=list)
    collisions: list[str] = field(default_factory=list)
    rules: list[inference.Rule] = field(default_factory=list)
    engines: list[str] = field(default_factory=list)  # those this server has, the one to prefer first
    written: dict[str, str] = field(default_factory=dict)  # rules edited by hand, by kind

    @property
    def fingerprint(self) -> str:
        """Tells one version of what is published from another."""
        return hashlib.sha256("\0".join([self.ontology_ttl, self.mapping_ttl, *(f"{k}{v}" for k, v in sorted(self.written.items()))]).encode()).hexdigest()


# --- before anything is written ---------------------------------------------------------------------------


def has(remote: Remote, procedure: str) -> bool:
    """Whether the server has *procedure*. Its own are in no table, so it has to be asked."""
    return remote.scalar(f"SELECT __proc_exists('{procedure}')") is not None


def missing(remote: Remote) -> list[str]:
    """The procedures this needs that the server does not have."""
    return [n for n in NEEDED if not has(remote, n)]


# What can apply the cross-references as a query runs, and the procedure that shows a server can.
ENGINES = {"macros": "DB.DBA.SPARQL_SPIN_GRAPH_TO_DEFSPIN", "spin": "DB.DBA.SPARQL_SPIN_GRAPH_TO_DEFSPIN",
           "shacl": "DB.DBA.SHACL_RULES_COMPILE_GRAPH", "builtin": "DB.DBA.RDFS_RULE_SET"}


def unsupported(remote: Remote, engines: list[str]) -> dict[str, str]:
    """The kinds of rules this server cannot make, each with the reason."""
    out = {}
    for engine, procedure in ENGINES.items():
        if engine in engines:
            continue
        out[engine] = f"This Virtuoso server does not have {procedure}."
        if engine == "shacl" and has(remote, "DB.DBA.SHACL_RULES_INSTALL"):
            out[engine] = f"This Virtuoso server has newer SHACL procedures, such as DB.DBA.SHACL_RULES_INSTALL, but not {procedure}, the one this demo uses."
    return out


def home(remote: Remote) -> str:
    """The address this server gives itself, for the base IRI to start from."""
    host = str(remote.scalar("SELECT cfg_item_value(virtuoso_ini_path(), 'URIQA', 'DefaultHost')") or "").strip().rstrip("/")
    port = str(remote.scalar("SELECT cfg_item_value(virtuoso_ini_path(), 'HTTPServer', 'ServerPort')") or "").strip()
    host = host.split("://")[-1] or "localhost"
    if ":" not in host and port.isdigit() and port != "80" and host in ("localhost", "127.0.0.1"):
        host += ":" + port
    return f"http://{host}/"


def is_ours(remote: Remote, names: Names) -> bool:
    return bool(int(remote.scalar(
        f"SPARQL DEFINE input:storage \"\" SELECT (COUNT(*) AS ?n) FROM <{names.mapping}> WHERE {{ <{names.mapping}> <{MARK}> \"{MARKED_BY}\" }}") or 0))


def published_version(remote: Remote, names: Names) -> str:
    """The fingerprint of what is published under this base IRI; empty if it was made before they were kept."""
    frame = remote.db.execute(f"SPARQL DEFINE input:storage \"\" SELECT ?v FROM <{names.mapping}> WHERE {{ <{names.mapping}> <{names.mapping}version> ?v }}")
    return str(frame.iloc[0, 0]).rstrip("\x00") if len(frame) else ""


def _collisions(remote: Remote, names: Names) -> list[str]:
    if is_ours(remote, names):
        return ["RDF Views made by this demo are already published under this base IRI. Remove them first."]
    out = [f"The graph <{g}> already holds triples." for g in (names.ontology, names.mapping, names.data) if remote.triples(g)]
    folder = "/" + urlsplit(names.base).path.split("/")[1]
    if int(remote.scalar(f"SELECT count(*) FROM DB.DBA.HTTP_PATH WHERE HP_LPATH = '{folder}' OR HP_LPATH LIKE '{folder}/%'") or 0):
        out.append(f"{folder} is already a virtual directory on this server.")
    return out


def _private(remote: Remote, tables: list[str]) -> list[str]:
    """Those of *tables* that the public SPARQL account cannot read."""
    out = []
    for table in tables:
        name = table.replace('"', "")
        granted = remote.scalar(
            "SELECT count(*) FROM DB.DBA.SYS_GRANTS g, DB.DBA.SYS_USERS u WHERE g.G_USER = u.U_ID AND u.U_NAME IN ('SPARQL', 'SPARQL_SELECT', 'public') "
            f"AND g.G_OP = 1 AND g.G_COL = '_all' AND g.G_OBJECT = {NARROW}", [name])
        if not int(granted or 0):
            out.append(table)
    return out


def compile_mapping(remote: Remote, names: Names, mapping_ttl: str) -> str:
    """The quad maps Virtuoso would make of a mapping. Leaves nothing behind."""
    scratch = names.base + "r2rml-preview#"
    try:
        remote.load(mapping_ttl, scratch)
        quad_maps = remote.text(f"DB.DBA.R2RML_MAKE_QM_FROM_G('{scratch}', '{names.data}')")
    finally:
        remote.clear(scratch)
    if "create" not in quad_maps:
        raise LinkedDataError("Virtuoso made no quad maps from the mapping.")
    return shared_graph(quad_maps)


def shared_graph(quad_maps: str) -> str:
    """*quad_maps* that leave room for stored triples in their graph, where the ontology goes too.

    As Virtuoso writes them, the graph of a view is exclusive: whatever is stored in it is hidden. A page about a
    row links to its class in that same graph, and would find nothing said about it.
    """
    return quad_maps.replace(" option (exclusive)", "")


COUNT_S = 20  # for a table whose size Virtuoso has not recorded


def nearly_empty(remote: Remote, tables: list[str]) -> list[str]:
    """Those of *tables* that live in another database and that Virtuoso takes to have no row, or one.

    Joining views of such a table can crash the server (seen on 08.03.3335), whatever the table really holds. Virtuoso goes by the
    size it has recorded. If there is none it will soon record what COUNT(*) says, which for SQLite is always 0, so that is asked here.
    """
    asked = {t.replace('"', "").casefold(): t for t in tables}
    frame = remote.db.execute("SELECT RT_NAME, (SELECT MAX(CAST(CS_N_ROWS AS INTEGER)) FROM DB.DBA.SYS_COL_STAT WHERE CS_TABLE = RT_NAME) FROM DB.DBA.SYS_REMOTE_TABLE")
    out = []
    for name, recorded in frame.itertuples(index=False):
        name = str(name).rstrip("\x00")
        if name.casefold() not in asked:
            continue
        rows = None if recorded is None or recorded != recorded else int(recorded)  # not a number, where nothing is recorded
        if rows is None:
            quoted = ".".join('"' + p.replace('"', '""') + '"' for p in name.split(".", 2))
            try:
                rows = int(remote.db.execute(f"SELECT COUNT(*) FROM {quoted}", timeout_s=COUNT_S).iloc[0, 0])
            except Exception:  # noqa: BLE001 - too many to count in time, or not to be read: publishing will tell
                continue
        if rows <= 1:
            out.append(name)
    return sorted(out)


def refuse_nearly_empty(remote: Remote, tables: list[str]) -> None:
    found = nearly_empty(remote, tables)
    if found:
        one = len(found) == 1
        raise LinkedDataError(f"Not published, to protect the server: Virtuoso takes {', '.join(found[:5])}{f' and {len(found) - 5} more' if len(found) > 5 else ''} to have "
                              f"no rows, or only one. A fault in Virtuoso can then stop the whole server when the views are queried. {'It is' if one else 'They are'} read from another "
                              f"database, and for SQLite this figure is always 0, whatever {'the table holds' if one else 'the tables hold'}. Leave {'it' if one else 'them'} out, or copy {'it' if one else 'them'} into Virtuoso.")


def prepare(remote: Remote, *, base: str, ontology_ttl: str, mapping_ttl: str, classes: list[str], tables: list[str],
            rules: list[inference.Rule] | None = None, written: dict[str, str] | None = None) -> Plan:
    """Compile the mapping and report what publishing would do. Leaves nothing behind."""
    names = Names(base)
    lacking = missing(remote)
    if lacking:
        raise LinkedDataError("This Virtuoso server lacks " + ", ".join(lacking) + ". Publishing needs a build whose R2RML support makes rewrite rules.")
    refuse_nearly_empty(remote, tables)
    quad_maps = compile_mapping(remote, names, mapping_ttl)
    return Plan(names, ontology_ttl, mapping_ttl, quad_maps, classes, _private(remote, tables), tables, _collisions(remote, names), rules or [],
                [engine for engine, procedure in ENGINES.items() if has(remote, procedure)] if rules else [], written or {})


# --- publishing and removing ------------------------------------------------------------------------------


class _Steps(list):
    def run(self, name: str, action: Callable[[], Any]) -> bool:
        try:
            jobs.checkpoint()
            self.append({"name": name, "status": "done", "detail": str(action() or "")})
            return True
        except Exception as exc:  # noqa: BLE001 - every failure is a step's result, shown on the page
            self.append({"name": name, "status": "failed", "detail": " ".join(str(a) for a in exc.args)[:600] or type(exc).__name__})
            return False
        except jobs.Cancelled:
            self.append({"name": name, "status": "cancelled", "detail": "Cancelled before this was done."})
            return False


def _rules(remote: Remote, names: Names) -> str:
    """Virtuoso's own rules, then two of them pointed at more useful answers."""
    remote.db.execute(
        f"SELECT connection_set('odbcdemo_rules', DB.DBA.R2RML_DEREF_RULES('{names.mapping}', '{names.data}', '{names.ontology}', '{names.ontology}'))")
    rows = []
    for i in range(int(remote.scalar("SELECT length(connection_get('odbcdemo_rules'))") or 0)):
        rows.append([str(remote.scalar(f"SELECT cast(aref(aref(connection_get('odbcdemo_rules'), {i}), {j}) as varchar)")) for j in range(3)])
    made = [r[1] for r in rows if r[0] == "dereferenceable"]
    wanted = {"/" + urlsplit(names.base).path.split("/")[1], urlsplit(names.ontology).path}
    if set(made) != wanted:
        raise LinkedDataError("; ".join(f"{r[1]}: {r[2]}" for r in rows if r[0] == "skipped") or "Virtuoso made no rewrite rules.")
    host = f"{urlsplit(names.base).scheme}://{urlsplit(names.base).netloc}"

    def enc(text: str) -> str:
        return f"DB.DBA.R2RML_REWRITE_ENC('{text}')"

    accept = "(text/rdf.n3)|(application/rdf.xml)|(text/n3)|(application/json)|(text/turtle)|(application/ld.json)|(application/n-triples)"
    for path in made:
        rule = "r2rml_deref" + re.sub(r"[/.\-]", "_", path)
        is_ontology = path == urlsplit(names.ontology).path
        graph, fragment = (names.ontology, "") if is_ontology else (names.data, "#this")
        # The page about an entity needs to be told which graph describes it.
        page = f"concat('/describe/?uri=', {enc(host)}, '%U', {enc(fragment)}, '&graph=', {enc(graph)})"
        remote.db.execute(f"SELECT DB.DBA.URLREWRITE_CREATE_REGEX_RULE('{rule}_html', 1, '([^#]*)', vector('path'), 1, {page}, vector('path'), null, null, 2, 303)")
        if is_ontology:
            # A client asking for ontology#Orders sends only the part before the #, so the answer is the whole ontology.
            query, paths = enc(f"CONSTRUCT {{ ?s ?p ?o }} FROM <{graph}> WHERE {{ ?s ?p ?o }}"), 0
        else:
            # Not DESCRIBE: over quad maps, 08.03.3335 names the wrong property for the links that point at an entity.
            it = f"{enc('<' + host)}, '%U', {enc(fragment + '>')}"
            query = (f"{enc('CONSTRUCT { ')}, {it}, {enc(' ?p ?o . ?s ?q ')}, {it}, {enc(f' }} FROM <{graph}> WHERE {{ {{ ')}, {it}, "
                     f"{enc(' ?p ?o } UNION { ?s ?q ')}, {it}, {enc(' } }')}")
            paths = 4
        fields = ", ".join(["'path'"] * paths + ["'*accept*'"])
        remote.db.execute(
            f"SELECT DB.DBA.URLREWRITE_CREATE_REGEX_RULE('{rule}_rdf', 1, '(/[^#]*)', vector('path'), 1, "
            f"concat('/sparql/?query=', {query}, '&format=%U'), vector({fields}), null, '{accept}', 2, null)")
    warnings = dict.fromkeys(r[2] for r in rows if r[0] == "warning")
    return f"{len(made)} virtual directories: {', '.join(made)}" + (". Note: " + "; ".join(warnings) if warnings else "")


def _grant(remote: Remote, tables: list[str], names: Names) -> str:
    for table in tables:
        remote.db.execute(f"GRANT SELECT ON {table} TO SPARQL_SELECT")
        quoted = table.replace("\\", "\\\\").replace('"', '\\"')
        remote.load(f'<{names.mapping}> <{names.mapping}granted> "{quoted}" .', names.mapping)
    return f"{len(tables)} tables" if tables else "already readable"


def _granted(remote: Remote, names: Names) -> list[str]:
    frame = remote.db.execute(f"SPARQL DEFINE input:storage \"\" SELECT ?t FROM <{names.mapping}> WHERE {{ <{names.mapping}> <{names.mapping}granted> ?t }}")
    return [str(t).rstrip("\x00") for t in frame.iloc[:, 0]] if len(frame) else []


def _note(remote: Remote, names: Names, what: str) -> None:
    """Record that something was made, before making it, so that removal knows of it."""
    remote.load(f'<{names.mapping}> <{names.mapping}{what}> "yes" .', names.mapping)


def _noted(remote: Remote, names: Names, what: str) -> bool:
    return bool(int(remote.scalar(
        f"SPARQL DEFINE input:storage \"\" SELECT (COUNT(*) AS ?n) FROM <{names.mapping}> WHERE {{ <{names.mapping}> <{names.mapping}{what}> ?o }}") or 0))


def _make_rules(remote: Remote, plan: Plan, engine: str) -> str:
    names = plan.names
    _note(remote, names, "ruleSet")
    remote.db.execute(f"SELECT DB.DBA.RDFS_RULE_SET('{names.rule_set}', '{names.ontology}')")
    if engine == "builtin":
        return f"rule set <{names.rule_set}>"
    library = names.library(engine)
    text = plan.written.get(engine) or (inference.macros(plan.rules, library) if engine == "macros" else getattr(inference, engine)(plan.rules))
    if engine != "macros":
        remote.load(text, names.rules)
    _note(remote, names, engine)
    if engine == "shacl":
        remote.db.execute(f"SELECT DB.DBA.SHACL_RULES_COMPILE_GRAPH('{names.rules}', '{library}')")
    else:
        remote.define(text if engine == "macros" else remote.text(f"DB.DBA.SPARQL_SPIN_GRAPH_TO_DEFSPIN('{names.rules}')"))
    return ("Edited rules" if engine in plan.written else f"{len(plan.rules)} rules") + f" in the library <{library}>, and the rule set <{names.rule_set}>"


def try_rules(remote: Remote, plan: Plan, engine: str) -> list[dict[str, Any]]:
    """Ask in shared terms, with the rules and without, and compare with the same question in the demo's own terms."""
    names = plan.names
    define = f"DEFINE input:inference '{names.rule_set}'" if engine == "builtin" else f"DEFINE input:macro-lib <{names.library(engine)}>"

    def found(query: str) -> set[str]:
        frame = remote.db.execute("SPARQL " + query)
        return {str(v).rstrip("\x00") for v in frame.iloc[:, 0] if v is not None} if len(frame) else set()

    server, out = "{0.scheme}://{0.netloc}".format(urlsplit(names.base)), []
    for trial in inference.trials(plan.rules, engine, names.data):
        query = f"{define}\n\n{trial.shared}"
        with_rules, own = found(query), found(trial.own)
        out.append({"query": query, "found": len(with_rules), "expected": len(own), "without": len(found(trial.shared)),
                    "ok": with_rules == own, "url": f"{server}/sparql/?query={quote(query, safe='')}"})
    return out


def knows_library(remote: Remote, library: str) -> bool:
    """Whether the server knows *library*. It may still know one that was dropped: the compiled copy stays in memory."""
    try:
        remote.db.execute(f"SPARQL define input:macro-lib <{library}> ASK WHERE {{ <nosuch> <nosuch> <nosuch> }}")
    except Exception as exc:  # noqa: BLE001 - the driver's own error class, told apart by what it says
        if "Unknown SPARQL macro library" in str(exc):
            return False
        raise
    return True


def quad_map_iri(names: Names) -> str:
    """The IRI R2RML_MAKE_QM_FROM_G gives the quad map of a graph."""
    return "urn:qm:" + hashlib.sha1(names.data.encode()).hexdigest()  # noqa: S324 - a name, not a safeguard


def has_quad_map(remote: Remote, names: Names) -> bool:
    return bool(int(remote.scalar(
        "SPARQL DEFINE input:storage \"\" SELECT (COUNT(*) AS ?n) FROM <http://www.openlinksw.com/schemas/virtrdf#> "
        f"WHERE {{ <http://www.openlinksw.com/schemas/virtrdf#DefaultQuadStorage-UserMaps> ?p <{quad_map_iri(names)}> }}") or 0))


def publish(remote: Remote, plan: Plan, *, open_tables: bool, engine: str = "", get: Callable[[str, str], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Load, compile, make the IRIs answer, and check that they do. Undoes itself if a step before the checks fails."""
    names, steps = plan.names, _Steps()
    clash = _collisions(remote, names)
    if clash:
        raise LinkedDataError(" ".join(clash))
    if plan.private_tables and not open_tables:
        raise LinkedDataError("The server's public SPARQL account cannot read these tables. Allow it, or nothing can be looked up.")
    if engine and engine not in plan.engines:
        raise LinkedDataError("This server cannot make rules of that kind.")
    mark = f'<{names.mapping}> <{MARK}> "{MARKED_BY}" ; <{names.mapping}version> "{plan.fingerprint}" .\n'
    ok = steps.run("Load the R2RML mapping", lambda: (remote.load(mark, names.mapping), remote.load(plan.mapping_ttl, names.mapping), f"<{names.mapping}>")[-1])
    ok = ok and steps.run("Load the ontology", lambda: (remote.load(plan.ontology_ttl, names.ontology), f"{remote.triples(names.ontology)} triples in <{names.ontology}>")[-1])

    def compile_mapping() -> str:
        remote.define(plan.quad_maps)
        if not has_quad_map(remote, names):
            raise LinkedDataError("Virtuoso reported no error, but the quad map is not there.")
        return f"{len(plan.classes)} classes in <{names.data}>"

    ok = ok and steps.run("Create the quad maps", compile_mapping)
    ok = ok and steps.run("Describe the terms beside the rows", lambda: (_note(remote, names, "terms"), remote.load(plan.ontology_ttl, names.data), f"{remote.triples(names.data)} triples in <{names.data}>")[-1])
    ok = ok and steps.run("Let the SPARQL account read the tables", lambda: _grant(remote, plan.private_tables, names))
    ok = ok and steps.run("Make the IRIs answer", lambda: _rules(remote, names))
    if engine:
        ok = ok and steps.run("Make the inference rules", lambda: _make_rules(remote, plan, engine))
    if not ok:
        undone: dict[str, Any] = {"removed": True, "steps": []}
        if is_ours(remote, names):  # or it was stopped before anything was made
            with jobs.commit("What was made is being removed again, so that nothing is left in part.", check=False):
                undone = remove(remote, names.base)
        return {"published": False, "cancelled": jobs.cancelled(), "undone": undone["removed"], "steps": [*steps, *undone["steps"]], "entities": [], "checks": [], "trials": []}
    # The views are up. What follows only looks at them, and can be left out.
    if not steps.run("Look up one row of each class", lambda: "") and jobs.cancelled():
        steps[-1].update(name="Check the published views", detail="Cancelled. The views are published, and were not checked.")
        return {"published": True, "steps": list(steps), "entities": [], "checks": [], "trials": []}
    steps.pop()
    entities: list[dict[str, Any]] = []
    steps.run("Look up one row of each class", lambda: (entities.extend(samples(remote, plan)), f"{sum(1 for e in entities if e['iri'])} of {len(plan.classes)} classes have rows")[-1])
    first = next((e["iri"] for e in entities if e["iri"]), None)
    checks = check_iris([i for i in (first, names.ontology + plan.classes[0]) if i], get or http_get)
    passed = sum(c["ok"] for c in checks)
    steps.append({"name": "Follow the IRIs over HTTP", "status": "done" if passed == len(checks) else "failed", "detail": f"{passed} of {len(checks)} answered as Linked Data should"})
    tried: list[dict[str, Any]] = []
    if engine:
        steps.run("Ask in shared terms", lambda: (tried.extend(try_rules(remote, plan, engine)),
                                                  f"{sum(t['ok'] for t in tried)} of {len(tried)} questions got the right answer" if tried else "none that these rules can answer over RDF Views")[-1])
        if not all(t["ok"] for t in tried):
            steps[-1]["status"] = "failed"
    return {"published": True, "steps": list(steps), "entities": entities, "checks": checks, "trials": tried}


def in_place(remote: Remote, names: Names, entities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The views published under this base IRI, read from the server and not from what the page now has."""
    views = remote.text(f"DB.DBA.R2RML_MAKE_QM_FROM_G('{names.mapping}', '{names.data}')")
    if _noted(remote, names, "terms"):  # since then they share their graph with the ontology
        views = shared_graph(views)
    if entities is None:
        frame = remote.db.execute(f"SPARQL DEFINE input:storage \"\" SELECT DISTINCT ?c FROM <{names.mapping}> WHERE {{ ?m <http://www.w3.org/ns/r2rml#class> ?c }}")
        found = [str(c).rstrip("\x00") for c in frame.iloc[:, 0]] if len(frame) else []
        entities = _samples(remote, names, sorted(c.removeprefix(names.ontology) for c in found if c.startswith(names.ontology)))
    return {"base": names.base, "quadMap": quad_map_iri(names), "quadMaps": views, "entities": entities,
            "graphs": {"rows": names.data, "ontology": names.ontology, "mapping": names.mapping}}


def _sweep_trial(remote: Remote, names: Names) -> None:
    """Clear away what an earlier try left behind, if it is that and nothing more."""
    if not remote.triples(names.mapping) and not has_quad_map(remote, names):
        return
    foreign = int(remote.scalar(f"SPARQL DEFINE input:storage \"\" SELECT (COUNT(*) AS ?n) FROM <{names.mapping}> WHERE {{ ?s ?p ?o . FILTER (!STRSTARTS(STR(?s), '{names.mapping}')) }}") or 0)
    if foreign or not remote.triples(names.mapping) or remote.triples(names.ontology):
        raise LinkedDataError(f"Something this demo did not make is at {names.base}, which is needed to try the new version out. Publish under another name instead.")
    if has_quad_map(remote, names):
        remote.define(f"DROP SILENT QUAD MAP <{quad_map_iri(names)}>")
    remote.clear(names.mapping)


def free_base(remote: Remote, base: str) -> str:
    """An address like *base* at which nothing is published yet."""
    stem = re.sub(r"-\d+$", "", base[:-1])
    return next((b for b in (f"{stem}-{n}/" for n in range(2, 30)) if not _collisions(remote, Names(b))), "")


def try_out(remote: Remote, plan: Plan) -> str:
    """Create the plan's quad maps under another name and drop them, to learn whether Virtuoso takes them."""
    base = plan.names.base
    names = Names(base[:-1] + "-trial/")
    _sweep_trial(remote, names)
    try:
        remote.load(plan.mapping_ttl.replace(base, names.base), names.mapping)
        remote.define(shared_graph(remote.text(f"DB.DBA.R2RML_MAKE_QM_FROM_G('{names.mapping}', '{names.data}')")))
        if not has_quad_map(remote, names):
            raise LinkedDataError("Virtuoso reported no error, but the quad map is not there.")
    finally:
        try:
            if has_quad_map(remote, names):
                remote.define(f"DROP SILENT QUAD MAP <{quad_map_iri(names)}>")
        finally:  # or the next try would find it in the way
            remote.clear(names.mapping)
    return "Virtuoso takes it"


def replace(remote: Remote, plan: Plan, *, open_tables: bool, engine: str = "", get: Callable[[str, str], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Publish *plan* in place of what this demo published before under the same base IRI, which stays until the new one was tried."""
    if not is_ours(remote, plan.names):
        raise LinkedDataError("Nothing made by this demo is published under this base IRI.")
    if plan.private_tables and not open_tables:
        raise LinkedDataError("The server's public SPARQL account cannot read these tables. Allow it, or nothing can be looked up.")
    if engine and engine not in plan.engines:
        raise LinkedDataError("This server cannot make rules of that kind.")
    steps = _Steps()
    if not steps.run("Try the new version out", lambda: try_out(remote, plan)):
        return {"published": False, "cancelled": jobs.cancelled(), "kept": True, "steps": list(steps), "entities": [], "checks": [], "trials": []}
    try:
        with jobs.commit("The earlier version is already being taken down, so the new one is put in its place."):
            gone = remove(remote, plan.names.base)
            steps += gone["steps"]
            if not gone["removed"]:
                return {"published": False, "steps": list(steps), "entities": [], "checks": [], "trials": []}
            # Taking the old one down also took back what it had let the public read, so that is given again.
            plan.private_tables = _private(remote, plan.tables)
            done = publish(remote, plan, open_tables=True, engine=engine, get=get)
    except jobs.Cancelled:
        return {"published": False, "cancelled": True, "kept": True, "steps": list(steps), "entities": [], "checks": [], "trials": []}
    return {**done, "steps": [*steps, *done["steps"]]}


def samples(remote: Remote, plan: Plan) -> list[dict[str, Any]]:
    return _samples(remote, plan.names, plan.classes)


def _samples(remote: Remote, names: Names, classes: list[str]) -> list[dict[str, Any]]:
    """One row of each class."""
    out = []
    for term in classes:
        frame = remote.db.execute(f"SPARQL SELECT ?s FROM <{names.data}> WHERE {{ ?s a <{names.ontology}{term}> }} LIMIT 1")
        out.append({"term": term, "iri": str(frame.iloc[0, 0]).rstrip("\x00") if len(frame) else None})
    return out


def remove(remote: Remote, base: str) -> dict[str, Any]:
    """Take away everything :func:`publish` made under *base*, and nothing else."""
    names, steps = Names(base), _Steps()
    if not is_ours(remote, names):
        raise LinkedDataError("Nothing made by this demo is published under this base IRI.")

    def forget_rules() -> str:
        # Dropping a library that is not there can hang the server. One that was noted may still never have been made.
        dropped = False
        for engine in ("macros", "spin", "shacl"):
            if _noted(remote, names, engine) and knows_library(remote, names.library(engine)):
                remote.define(f"DROP SILENT SPIN LIBRARY <{names.library(engine)}>")
                dropped = True
        if _noted(remote, names, "shacl"):
            remote.clear(names.library("shacl") + ":spin")  # where the server puts the SPIN it makes from SHACL
        if not _noted(remote, names, "ruleSet"):
            return "none made"
        remote.db.execute(f"SELECT DB.DBA.RDFS_RULE_SET('{names.rule_set}', '{names.ontology}', 1)")
        remote.clear(names.rules)
        return "removed" + ("; the server keeps a compiled copy in memory until it restarts, used only by a query that names the library" if dropped else "")

    steps.run("Remove the inference rules", forget_rules)
    steps.run("Remove the virtual directories and rewrite rules", lambda: f"{remote.scalar(f'''SELECT DB.DBA.R2RML_DROP_DEREF_RULES('{names.data}')''')} removed")

    def drop() -> str:
        if not has_quad_map(remote, names):
            return "none to drop"
        remote.define(f"DROP SILENT QUAD MAP <{quad_map_iri(names)}>")
        if has_quad_map(remote, names):
            raise LinkedDataError("The quad map is still there.")
        return "dropped"

    steps.run("Drop the quad maps", drop)

    def take_back() -> str:
        tables = _granted(remote, names)
        for table in tables:
            remote.db.execute(f"REVOKE SELECT ON {table} FROM SPARQL_SELECT")
        return f"{len(tables)} tables"

    steps.run("Take back the permission to read the tables", take_back)
    steps.run("Clear the ontology", lambda: (remote.clear(names.ontology), _noted(remote, names, "terms") and remote.clear(names.data)) and "cleared")
    # Last, and only if all went well: it holds the mark that allows another try.
    if all(s["status"] == "done" for s in steps):
        steps.run("Clear the mapping", lambda: remote.clear(names.mapping) or "cleared")
    return {"removed": all(s["status"] == "done" for s in steps), "steps": list(steps)}


# --- do the IRIs answer? ----------------------------------------------------------------------------------


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any) -> None:
        return None


def http_get(iri: str, accept: str) -> dict[str, Any]:
    """One request, with no redirect followed."""
    request = urllib.request.Request(iri.split("#")[0], headers={"Accept": accept, "User-Agent": MARKED_BY})
    try:
        with urllib.request.build_opener(_Stay).open(request, timeout=20) as response:
            return {"status": response.status, "type": response.headers.get_content_type(), "location": "", "body": response.read(2_000_000).decode("utf-8", "replace")}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "type": exc.headers.get_content_type(), "location": exc.headers.get("Location") or "", "body": ""}
    except (OSError, ValueError) as exc:
        return {"status": None, "type": "", "location": "", "body": "", "error": str(exc)[:200]}


def check_iris(iris: list[str], get: Callable[[str, str], dict[str, Any]]) -> list[dict[str, Any]]:
    """Each IRI as a program asks for it (RDF about it) and as a browser does (a 303 to a page about it)."""
    from rdflib import Graph, URIRef

    out = []
    for iri in iris:
        answer = get(iri, "text/turtle")
        said = 0
        if answer["status"] == 200:
            try:
                said = len(list(Graph().parse(data=answer["body"], format="turtle").predicate_objects(URIRef(iri))))
            except Exception:  # noqa: BLE001 - not Turtle: it says nothing about the IRI
                pass
        out.append({"iri": iri, "as": "a program", "ok": said > 0, "detail": f"{answer['status'] or answer.get('error')}, {said} statements about it"})
        page = get(iri, "text/html")
        ok = page["status"] == 303 and "/describe/" in page["location"]
        out.append({"iri": iri, "as": "a browser", "ok": ok, "detail": f"{page['status'] or page.get('error')}" + (f" to {page['location']}" if page["location"] else ""), "page": page["location"] if ok else ""})
    return out
