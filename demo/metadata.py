"""Is Virtuoso's own record of its RDF Views sound, and mending it when it is not.

Virtuoso keeps every quad map as triples in a system graph. A crash can leave pieces there with parts missing, and from then on
every quad map statement fails, whatever view it is about: nothing can be published, replaced or dropped. Dropping one anyway leaves
more such pieces. So this is checked before and after any change.

The usual damage is in pieces that no quad map uses any more. Virtuoso's own audit (``RDF_AUDIT_METADATA``) finds them but, on
08.03.3335, mends them at none of its levels. Here they are copied aside and taken out, and nothing that a view uses is touched.
"""

from __future__ import annotations

import re
import time
from typing import Any

from linkeddata import NARROW, LinkedDataError, Remote, _Steps

SYSTEM = "http://www.openlinksw.com/schemas/virtrdf#"
COPIES = "urn:auto-ontology-odbc-demo:metadata-copy:"
PIECE = "sys:qmv-"  # what Virtuoso calls the pieces it makes for the values of a quad map
# What the audit says around an error, not about it.
_ASIDE = ("The previous error", "You may wish", "With the mode 3", "This is especially", "Before trying")


def _audit(remote: Remote, level: int) -> list[str]:
    cursor = remote.db.conn.cursor()
    try:
        cursor.execute(f"DB.DBA.RDF_AUDIT_METADATA({level}, '*')")
        rows = [[str(v or "").rstrip("\x00") for v in row[:2]] for row in cursor.fetchall()] if cursor.description else []
    finally:
        cursor.close()
    return list(dict.fromkeys(said for state, said in rows if state != "00000" and not said.startswith(_ASIDE)))


def check(remote: Remote) -> dict[str, Any]:
    """Virtuoso's audit at level 1, which mends nothing, though it does load its built-in records afresh."""
    problems = _audit(remote, 1)
    return {"sound": not problems, "problems": problems}


def loose(remote: Remote) -> list[str]:
    """The pieces that no quad map and no storage leads to."""
    frame = remote.db.execute(f'SPARQL DEFINE input:storage "" SELECT ?s ?p ?o FROM <{SYSTEM}> WHERE {{ ?s ?p ?o }}')
    leads: dict[str, list[str]] = {}
    seen: set[str] = set()
    for s, p, o in ([str(v).rstrip("\x00") for v in row] for row in frame.itertuples(index=False)):
        leads.setdefault(s, []).append(o)
        if p.endswith("#type") and o in (SYSTEM + "QuadMap", SYSTEM + "QuadStorage"):
            seen.add(s)
    if not seen:
        raise LinkedDataError("Virtuoso's record of its views could not be read.")
    todo = list(seen)
    while todo:
        for o in leads.get(todo.pop(), []):
            if o in leads and o not in seen:
                seen.add(o)
                todo.append(o)
    return sorted(s for s in leads if s.startswith(PIECE) and s not in seen)


def diagnose(remote: Remote) -> dict[str, Any]:
    """What the audit finds, and whether taking out loose pieces would mend it."""
    found = check(remote)
    if found["sound"]:
        return {**found, "loose": 0, "mendable": False}
    named = {n for said in found["problems"] for n in re.findall(r"JSO instance <([^>]*)>", said)}
    pieces = set(loose(remote))
    return {**found, "loose": len(pieces), "mendable": bool(named) and named <= pieces, "inUse": sorted(named - pieces)[:10]}


def mend(remote: Remote) -> dict[str, Any]:
    """Take out the loose pieces, after copying them to a graph of their own."""
    steps, copy = _Steps(), COPIES + time.strftime("%Y%m%d%H%M%S")
    pieces = loose(remote)

    def aside() -> str:
        # By SQL, as these names hold quotation marks, which no SPARQL statement can write.
        for piece in pieces:
            remote.db.execute(f"INSERT SOFT DB.DBA.RDF_QUAD (G, S, P, O) SELECT iri_to_id('{copy}'), S, P, O FROM DB.DBA.RDF_QUAD WHERE G = iri_to_id('{SYSTEM}') AND S = iri_to_id({NARROW}, 0)", [piece])
        kept = remote.triples(copy)
        if pieces and not kept:
            raise LinkedDataError("The copy is empty, so nothing was taken out.")
        return f"{len(pieces)} pieces, {kept} triples, in <{copy}>"

    def take_out() -> str:
        for piece in pieces:
            remote.db.execute(f"DELETE FROM DB.DBA.RDF_QUAD WHERE G = iri_to_id('{SYSTEM}') AND S = iri_to_id({NARROW}, 0)", [piece])
        left = len(loose(remote))
        if left:
            raise LinkedDataError(f"{left} are still there.")
        return f"{len(pieces)} pieces that no view used"

    if steps.run("Copy the loose pieces aside", aside):
        steps.run("Take them out", take_out)
    return _after(remote, steps)


def virtuosos_own(remote: Remote) -> dict[str, Any]:
    """Virtuoso's repair, its audit at level 2, after its own backup. It also drops IRI and literal classes that no view uses, whoever made them."""
    steps, copy = _Steps(), COPIES + time.strftime("%Y%m%d%H%M%S")
    if steps.run("Back up Virtuoso's record of its views", lambda: (remote.scalar(f"SELECT DB.DBA.RDF_BACKUP_METADATA(0, '{copy}')"), f"in <{copy}>")[-1]):
        steps.run("Run Virtuoso's own repair", lambda: (_audit(remote, 2), "level 2")[-1])
    return _after(remote, steps)


def _after(remote: Remote, steps: _Steps) -> dict[str, Any]:
    now = diagnose(remote)
    steps.append({"name": "Check again", "status": "done" if now["sound"] else "failed", "detail": "sound" if now["sound"] else "; ".join(now["problems"])[:600]})
    return {**now, "steps": list(steps)}
