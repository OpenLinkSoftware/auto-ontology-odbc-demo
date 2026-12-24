"""Virtuoso's record of its views: finding damage, and taking out only what no view uses."""

from __future__ import annotations

import pytest

from test_server import server, shop  # noqa: F401 - shop is a fixture

import linkeddata  # noqa: E402
import metadata  # noqa: E402

V, A = metadata.SYSTEM, "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
LOOSE, USED = 'sys:qmv-1-atable-tbl0-"x"."Größe"', 'sys:qmv-2-atable-tbl0-"x"."y"'
SOUND = [(V + "DefaultQuadStorage", A + "type", V + "QuadStorage"), (V + "DefaultQuadStorage", V + "maps", "urn:qm:1"), ("urn:qm:1", A + "type", V + "QuadMap"), ("urn:qm:1", V + "value", "sys:qmv-2"),
         ("sys:qmv-2", V + "tables", USED), (USED, A + "type", V + "QuadMapATable"), ("http://else/format", A + "type", V + "QuadMapFormat"), ("r2rml:format", A + "type", V + "QuadMapFormat")]
DAMAGE = [("sys:qmv-1-atables", A + "_1", LOOSE), (LOOSE, A + "type", V + "QuadMapATable")]


class Virtuoso:
    """Its system graph, and an audit that finds the pieces named in *bad*. Like the real one, it mends nothing."""

    def __init__(self, triples: list, bad: tuple = (), refuses: str = "") -> None:
        self.db = self.conn = self
        self.triples_, self.bad, self.refuses, self.copied, self.levels, self.rows = list(triples), bad, refuses, [], [], []
        self.description = True

    def cursor(self):
        return self

    def close(self) -> None:
        pass

    def fetchall(self) -> list:
        return self.rows

    def scalar(self, sql: str):
        self.levels.append("backup")

    def triples(self, graph: str) -> int:
        assert graph.startswith(metadata.COPIES)
        return len(self.copied)

    def execute(self, sql: str, params=None):
        if "RDF_AUDIT" in sql:
            self.levels.append(int(sql.split("(")[1][0]))
            here = [b for b in self.bad if any(s == b for s, *_ in self.triples_)]
            self.rows = [("00000", "Built-in metadata were reloaded"), *(x for b in here for x in (("22023", f"Uninitialized property qmvaTableName in JSO instance <{b}> of type <T>"), ("42000", "The previous error can not be fixed automatically now.")))]
            return None
        if sql.startswith("SPARQL"):
            return server.pd.DataFrame(self.triples_)
        if self.refuses and self.refuses in sql:
            raise linkeddata.LinkedDataError("no")
        mine = [t for t in self.triples_ if t[0] == params[0]]
        if sql.startswith("INSERT"):
            self.copied += mine
        else:
            assert sql.startswith("DELETE") and V in sql
            self.triples_ = [t for t in self.triples_ if t not in mine]
        return None


def test_a_sound_record_is_said_to_be_so_and_not_read_through() -> None:
    assert metadata.diagnose(Virtuoso(SOUND)) == {"sound": True, "problems": [], "loose": 0, "mendable": False}


def test_damage_in_loose_pieces_can_be_mended_and_nothing_else_is_touched() -> None:
    remote = Virtuoso(SOUND + DAMAGE, (LOOSE,))
    found = metadata.diagnose(remote)
    assert found["mendable"] and found["loose"] == 2 and len(found["problems"]) == 1
    done = metadata.mend(remote)
    assert done["sound"] and [s["status"] for s in done["steps"]] == ["done"] * 3
    assert remote.triples_ == SOUND and sorted(remote.copied) == sorted(DAMAGE) and set(remote.levels) == {1}


def test_damage_in_a_piece_a_view_uses_is_not_offered_that_repair() -> None:
    found = metadata.diagnose(Virtuoso(SOUND + DAMAGE, (LOOSE, USED)))
    assert not found["mendable"] and found["inUse"] == [USED]


def test_nothing_is_taken_out_that_was_not_copied_first() -> None:
    remote = Virtuoso(SOUND + DAMAGE, (LOOSE,), refuses="INSERT")
    done = metadata.mend(remote)
    assert not done["sound"] and remote.triples_ == SOUND + DAMAGE


def test_a_record_that_cannot_be_read_is_never_taken_for_loose_pieces() -> None:
    with pytest.raises(linkeddata.LinkedDataError, match="could not be read"):
        metadata.loose(Virtuoso(DAMAGE))


def test_virtuosos_own_repair_is_backed_up_first_and_checked_after() -> None:
    remote = Virtuoso(SOUND + DAMAGE, (LOOSE,))
    done = metadata.virtuosos_own(remote)
    assert remote.levels == ["backup", 2, 1] and not done["sound"] and done["steps"][-1]["status"] == "failed"


@pytest.fixture
def damaged(shop, monkeypatch: pytest.MonkeyPatch) -> Virtuoso:  # noqa: F811
    remote = Virtuoso(SOUND + DAMAGE, (LOOSE,))
    monkeypatch.setattr(server, "_publisher", lambda _: remote)
    monkeypatch.setattr(linkeddata, "refuse_nearly_empty", lambda *_: None)
    shop.cache["plan"] = type("Plan", (), {"names": linkeddata.Names("http://localhost:8890/x/"), "tables": []})()
    return remote


def test_nothing_is_changed_while_the_record_is_damaged(damaged, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("publish", "replace", "remove"):
        monkeypatch.setattr(linkeddata, name, lambda *_, **__: pytest.fail("changed"))
    base = {"base": "http://localhost:8890/x/"}
    for done in (server.api_views_publish({**base, "replace": True}), server.api_views_publish(base), server.api_views_remove(base)):
        assert done["damage"]["mendable"] and not done.get("published") and not done.get("removed")
    assert server.api_metadata({"repair": "loose"})["sound"] and server.api_metadata({})["sound"]
    with pytest.raises(server.ApiError, match="no such repair"):
        server.api_metadata({"repair": "all"})


def test_a_change_that_leaves_damage_says_so(damaged, monkeypatch: pytest.MonkeyPatch) -> None:
    damaged.bad = ()
    monkeypatch.setattr(linkeddata, "remove", lambda *_: setattr(damaged, "bad", (LOOSE,)) or {"removed": True, "steps": []})
    done = server.api_views_remove({"base": "http://localhost:8890/x/"})
    assert done["removed"] and done["damage"]["mendable"] and "damaged after" in done["steps"][-1]["detail"]
