"""Lets a Virtuoso server read the tables of another database, so that its RDF Views can be made over them.

Virtuoso is where the views live, whatever database the rows are in. It reaches that database over ODBC by the same
DSN, on its own machine, and attaches each table under a name of its own. The rows stay where they are.

Tables that were attached before are used as they are. What this demo attaches it writes down in a graph, and only
that is ever detached, and only if it is still an attached table: dropping one forgets the link, not the data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import jobs
from linkeddata import MARK, MARKED_BY, NARROW, LinkedDataError, Remote, _Steps

REGISTRY = "urn:auto-ontology-odbc-demo:attached"


@dataclass
class Table:
    source: str  # as SQL on the source names it, which is how the mapping knows it
    remote: list[str]  # its parts there, as Virtuoso is to ask for it
    key: list[str]
    columns: list[str]
    local: tuple[str, str, str] = ("", "", "")  # in Virtuoso
    attached: bool = False

    @property
    def name(self) -> str:
        return ".".join(self.local)


@dataclass
class Source:
    dsn: str
    visible: bool  # whether Virtuoso has such a DSN
    known: bool  # whether it has a login for it
    tables: list[Table] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return bool(self.tables) and all(t.attached for t in self.tables)


def quoted(parts: list[str] | tuple[str, ...]) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts)


def _text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "source"


def _column(remote: Remote, sql: str, params: list[Any] | None = None) -> list[str]:
    frame = remote.db.execute(sql, params)
    return [str(v).rstrip("\x00") for v in frame.iloc[:, 0]] if len(frame) else []


def look(remote: Remote, dsn: str, tables: list[Table], owner: str) -> Source:
    """What Virtuoso knows of a DSN and its tables, and what each is or would be called there. Changes nothing."""
    known = [d for d in _column(remote, "SELECT DS_DSN FROM DB.DBA.SYS_DATA_SOURCE") if d.casefold() == dsn.casefold()]
    out = Source(known[0] if known else dsn, bool(known) or _has_dsn(remote, dsn), bool(known), tables)
    there = {}
    if known:
        frame = remote.db.execute(f"SELECT RT_NAME, RT_REMOTE_NAME FROM DB.DBA.SYS_REMOTE_TABLE WHERE RT_DSN = {_text(known[0])}")
        for name, far in frame.itertuples(index=False):
            there.setdefault(str(far).rstrip("\x00").replace('"', "").casefold(), []).append(str(name).rstrip("\x00"))
    for t in tables:
        # The same table may have been attached by a longer or a shorter name.
        ways = {".".join(t.remote[n:]).casefold() for n in range(len(t.remote))}
        for far, locals_ in there.items():
            if not (far in ways or any(far.endswith("." + w) for w in ways if w == ".".join(t.remote).casefold())):
                continue
            for name in locals_:
                if name.count(".") == 2 and {c.casefold() for c in t.columns} <= {c.casefold() for c in _columns(remote, name)}:
                    t.local, t.attached = tuple(name.split(".")), True  # type: ignore[assignment]
        if not t.attached:
            catalog = _slug(dsn)
            if _exists(remote, f"{catalog}.{_slug(owner)}.{t.remote[-1]}"):  # taken by something else
                catalog = "aodemo_" + catalog
            t.local = (catalog, _slug(owner), t.remote[-1])
    return out


def _has_dsn(remote: Remote, dsn: str) -> bool:
    count = int(remote.scalar("SELECT cast(length(sql_data_sources(1)) as integer)") or 0)
    return any(str(remote.scalar(f"SELECT cast(aref(aref(sql_data_sources(1), {i}), 0) as varchar)")).casefold() == dsn.casefold() for i in range(count))


def _columns(remote: Remote, name: str) -> list[str]:
    return _column(remote, f'SELECT "COLUMN" FROM DB.DBA.SYS_COLS WHERE "TABLE" = {NARROW}', [name])


def _exists(remote: Remote, name: str) -> bool:
    return bool(int(remote.scalar(f"SELECT count(*) FROM DB.DBA.SYS_KEYS WHERE KEY_TABLE = {NARROW}", [name]) or 0))


def _is_attached(remote: Remote, name: str) -> bool:
    return bool(int(remote.scalar(f"SELECT count(*) FROM DB.DBA.SYS_REMOTE_TABLE WHERE RT_NAME = {NARROW}", [name]) or 0))


def _note(remote: Remote, kind: str, name: str) -> None:
    remote.load(f'<{REGISTRY}:{kind}:{quote(name, safe="")}> <{REGISTRY}:{kind}> "{name}" .', REGISTRY)


def _noted(remote: Remote, kind: str) -> list[str]:
    return _column(remote, f'SPARQL DEFINE input:storage "" SELECT ?n FROM <{REGISTRY}> WHERE {{ ?s <{REGISTRY}:{kind}> ?n }}')


def attach(remote: Remote, source: Source, user: str = "", password: str = "", most: int = 10_000) -> dict[str, Any]:
    """Attach what is not attached yet, *most* tables at a time, as each takes seconds. Virtuoso keeps the login, as it reads the rows whenever it is asked."""
    if not source.visible:
        raise LinkedDataError(f"This Virtuoso server has no DSN called {source.dsn}. Define it on the machine Virtuoso runs on, then try again.")
    steps = _Steps()
    if not source.known:
        def connect() -> str:
            _note(remote, "source", source.dsn)
            remote.db.execute(f"SELECT DB.DBA.vd_remote_data_source({_text(source.dsn)}, '', {NARROW}, {NARROW})", [user, password])
            source.known = True
            return f"{source.dsn}, " + (f"as {user}" if user else "with the login the DSN has")

        if not steps.run("Connect Virtuoso to the source", connect):
            _forget_sources(remote)
            return {"ready": False, "failed": [steps[-1]["detail"]], "steps": list(steps)}
    failed, done = [], 0
    for t in source.tables:
        if t.attached or done + len(failed) >= most:
            continue
        jobs.checkpoint()  # between tables: those attached so far stay, and are in the register
        try:
            _note(remote, "table", t.name)
            key = f" PRIMARY KEY ({', '.join(quoted([k]) for k in t.key)})" if t.key else ""
            remote.db.execute(f"ATTACH TABLE {quoted(t.remote)}{key} AS {quoted(t.local)} FROM {_text(source.dsn)}")
            if not _is_attached(remote, t.name):
                raise LinkedDataError("Virtuoso reported no error, but the table is not there.")
            t.attached, done = True, done + 1
        except Exception as exc:  # noqa: BLE001 - each table's failure is told, and the others go on
            failed.append(f"{t.remote[-1]}: " + (" ".join(str(a) for a in exc.args)[:300] or type(exc).__name__))
    if failed:  # what is not there is not ours: the name may come to be used by someone else
        _keep(remote, "table", [n for n in ours(remote) if _is_attached(remote, n)])
    already = sum(t.attached for t in source.tables) - done
    detail = f"{done} attached" + (f", {already} were already" if already else "") + ("" if not failed else "; " + "; ".join(failed[:5]) + (f"; and {len(failed) - 5} more" if len(failed) > 5 else ""))
    steps.append({"name": "Attach the tables", "status": "failed" if failed else "done", "detail": detail})
    return {"ready": source.ready, "failed": failed, "steps": list(steps)}


def _in_use(remote: Remote) -> str:
    """The tables and queries of every mapping this demo has published on the server, as one text."""
    return "\n".join(_column(remote, 'SPARQL DEFINE input:storage "" SELECT ?t WHERE { GRAPH ?g { ?g <' + MARK + '> "' + MARKED_BY + '" . ?s ?p ?t . '
                             "FILTER (?p IN (<http://www.w3.org/ns/r2rml#tableName>, <http://www.w3.org/ns/r2rml#sqlQuery>)) } }")).replace('"', "").casefold()


def _forget_sources(remote: Remote) -> list[str]:
    """Drop the login of each source this demo connected, once nothing is attached through it."""
    gone = []
    for dsn in _noted(remote, "source"):
        if not int(remote.scalar(f"SELECT count(*) FROM DB.DBA.SYS_REMOTE_TABLE WHERE RT_DSN = {_text(dsn)}") or 0):
            remote.db.execute(f"DELETE FROM DB.DBA.SYS_DATA_SOURCE WHERE DS_DSN = {_text(dsn)}")
            gone.append(dsn)
    _keep(remote, "source", [d for d in _noted(remote, "source") if d not in gone])
    return gone


def _keep(remote: Remote, kind: str, names: list[str]) -> None:
    other = "table" if kind == "source" else "source"
    kept = {kind: names, other: _noted(remote, other)}
    remote.clear(REGISTRY)
    for k, several in kept.items():
        for name in several:
            _note(remote, k, name)


def ours(remote: Remote) -> list[str]:
    return _noted(remote, "table")


def detach(remote: Remote) -> dict[str, Any]:
    """Detach the tables this demo attached, except those that published views still read."""
    steps, used = _Steps(), _in_use(remote)
    mine = ours(remote)
    busy = [n for n in mine if n.casefold() in used]

    def drop() -> str:
        # Only ever a link to a table elsewhere, never a table of Virtuoso's own that has taken its name since.
        going = [n for n in mine if n not in busy and _is_attached(remote, n)]
        # Attaching brings the source's foreign keys along, and a table that another refers to cannot be dropped.
        frame = remote.db.execute("SELECT DISTINCT FK_TABLE, FK_NAME, PK_TABLE FROM DB.DBA.SYS_FOREIGN_KEYS")
        for child, key, parent in ([str(v).rstrip("\x00") for v in row] for row in frame.itertuples(index=False)):
            # Virtuoso also links tables that were attached before to one that comes later, so the other may not be among ours.
            if parent in going and (child in going or _is_attached(remote, child)):
                remote.db.execute(f"ALTER TABLE {quoted(child.split('.', 2))} DROP CONSTRAINT {quoted([key])}")
        for name in going:
            remote.db.execute(f"DROP TABLE {quoted(name.split('.', 2))}")
        _keep(remote, "table", busy)
        return f"{len(mine) - len(busy)} detached" + (f", {len(busy)} still used by published views" if busy else "")

    steps.run("Detach the tables", drop)
    steps.run("Forget the logins", lambda: "; ".join(f"the login for {d} was forgotten" for d in _forget_sources(remote)) or "no login was this demo's to forget")
    return {"detached": all(s["status"] == "done" for s in steps) and not busy, "steps": list(steps)}
