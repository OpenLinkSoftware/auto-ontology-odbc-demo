"""Cancelling: what is stopped at once, what is let finish, and that nothing is left half done."""

from __future__ import annotations

import http.client
import json
import threading
import time

import pytest

from test_linked_data import BASE, Remote, answers, plan, rewrite_rules  # noqa: F401 - the last is a fixture
from test_server import server, shop  # noqa: F401 - shop is a fixture

import attach  # noqa: E402
import jobs  # noqa: E402
import linkeddata  # noqa: E402

pyodbc = server.pyodbc


class Slow:
    """A cursor whose statement runs until it is stopped, or for a moment if the driver does not listen."""

    def __init__(self, deaf: bool = False, driver: str = "sqlite3odbc.so") -> None:
        self.driver = driver
        self.stopped, self.deaf, self.ran, self.rolled_back, self.autocommit = threading.Event(), deaf, [], 0, False

    def cursor(self):
        return self

    def cancel(self) -> None:
        if not self.deaf:
            self.stopped.set()

    def getinfo(self, _: int) -> str:
        return self.driver

    def rollback(self) -> None:
        self.rolled_back += 1

    def execute(self, sql: str):
        self.ran.append(sql)
        if sql == "slow" and self.stopped.wait(0.3 if self.deaf else 5):
            raise pyodbc.Error("HY008", "Operation canceled")
        return self


def start(work, name: str = "j") -> tuple[threading.Thread, list]:
    """Run *work* as a job in another thread. What came of it is put in the list."""
    came: list = []

    def run() -> None:
        try:
            with jobs.job(name):
                came.append(work())
        except jobs.Cancelled as exc:
            came.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, came


def until(true) -> None:
    for _ in range(300):
        if true():
            return
        time.sleep(0.01)
    raise AssertionError("it did not happen")


def test_a_running_statement_is_stopped_and_nothing_after_it_runs() -> None:
    slow = Slow()
    cursor = jobs.Connection(slow).cursor()
    thread, came = start(lambda: [cursor.execute(s) for s in ("slow", "next")])
    until(lambda: slow.ran)
    began = time.monotonic()
    assert jobs.cancel("j") == {"stopping": True, "waits": False, "deaf": False}
    thread.join(3)
    assert isinstance(came[0], jobs.Cancelled) and slow.ran == ["slow"] and slow.rolled_back == 1 and time.monotonic() - began < 1


def test_a_driver_that_cannot_stop_a_statement_still_stops_before_the_next() -> None:
    slow = Slow(deaf=True)
    cursor = jobs.Connection(slow).cursor()
    thread, came = start(lambda: [cursor.execute(s) for s in ("slow", "next")])
    until(lambda: slow.ran)
    jobs.cancel("j")
    thread.join(3)
    assert isinstance(came[0], jobs.Cancelled) and slow.ran == ["slow"]


@pytest.mark.parametrize("driver", ["virtodbc.so", "OpenLink Virtuoso", "virtodbcu_r.dll"])
def test_virtuosos_driver_is_never_sent_a_cancel_as_that_ends_the_process(driver: str) -> None:
    slow = Slow(deaf=True, driver=driver)
    slow.cancel = lambda: pytest.fail("the process would be gone")
    cursor = jobs.Connection(slow).cursor()
    cursor.cancel()  # nor by the connector, when a statement takes too long
    thread, came = start(lambda: [cursor.execute(s) for s in ("slow", "next")])
    until(lambda: slow.ran)
    assert jobs.cancel("j") == {"stopping": True, "waits": False, "deaf": True}
    thread.join(3)
    assert isinstance(came[0], jobs.Cancelled) and slow.ran == ["slow"]


def test_no_handler_takes_cancelling_for_a_failure_and_the_cleaning_up_runs() -> None:
    slow = Slow()
    cursor = jobs.Connection(slow).cursor()

    def work() -> None:
        try:
            try:
                cursor.execute("slow")
            except Exception:  # noqa: BLE001
                pytest.fail("noted and passed over")
        finally:
            cursor.execute("clean up")

    thread, came = start(work)
    until(lambda: slow.ran)
    jobs.cancel("j")
    thread.join(3)
    assert isinstance(came[0], jobs.Cancelled) and slow.ran == ["slow", "clean up"]


def test_a_change_is_let_finish_and_a_commitment_kept() -> None:
    slow = Slow(deaf=True)
    slow.cancel = lambda: pytest.fail("cut off")
    cursor, reached = jobs.Connection(slow).cursor(), threading.Event()

    def change() -> str:
        with jobs.whole():
            cursor.execute("slow")
            cursor.execute("the rest of it")
            with jobs.commit("too late"):
                reached.set()
                time.sleep(0.2)
                jobs.checkpoint()
        return "done"

    thread, came = start(change)
    until(lambda: slow.ran)
    assert jobs.cancel("j") == {"stopping": True, "waits": True, "deaf": False}
    thread.join(3)
    assert isinstance(came[0], jobs.Cancelled) and slow.ran == ["slow", "the rest of it"] and not reached.is_set()
    thread, came = start(change)
    reached.wait(3)
    assert jobs.cancel("j") == {"stopping": False, "why": "too late"}
    thread.join(3)
    assert came == ["done"]


def test_cancelling_what_is_over_is_said_to_be_too_late_and_work_outside_a_job_is_unaffected() -> None:
    assert not jobs.cancel("gone")["stopping"]
    slow = Slow()
    jobs.checkpoint()
    with jobs.whole(), jobs.commit("x"):
        jobs.Connection(slow).cursor().execute("quick")
    assert slow.ran == ["quick"]


# --- publishing -------------------------------------------------------------------------------------------


def cancel_at(monkeypatch: pytest.MonkeyPatch, step: str) -> list[dict]:
    """Have someone cancel just before the step of that name. Returns what they were told."""
    run, told = linkeddata._Steps.run, []

    def stepped(self, name: str, action):
        if name == step and not told:
            told.append(jobs.cancel("j"))
        return run(self, name, action)

    monkeypatch.setattr(linkeddata._Steps, "run", stepped)
    return told


def work(action) -> dict:
    with jobs.job("j"), jobs.whole():
        return action()


@pytest.mark.parametrize("step", ["Load the R2RML mapping", "Load the ontology", "Create the quad maps", "Describe the terms beside the rows", "Let the SPARQL account read the tables", "Make the IRIs answer"])
def test_a_cancelled_publication_leaves_nothing(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    remote = Remote()
    ready = plan(remote)
    cancel_at(monkeypatch, step)
    done = work(lambda: linkeddata.publish(remote, ready, open_tables=True, get=answers))
    assert not done["published"] and done["cancelled"] and done["undone"] and remote.graphs == {} and not remote.quad_map
    assert next(s for s in done["steps"] if s["name"] == step)["status"] == "cancelled"


def test_cancelling_the_checks_leaves_the_views_published(monkeypatch: pytest.MonkeyPatch) -> None:
    remote = Remote()
    ready = plan(remote)
    cancel_at(monkeypatch, "Look up one row of each class")
    done = work(lambda: linkeddata.publish(remote, ready, open_tables=True, get=lambda *_: pytest.fail("checked")))
    assert done["published"] and remote.quad_map and "were not checked" in done["steps"][-1]["detail"]


@pytest.mark.parametrize(("step", "stops"), [("Try the new version out", True), ("Drop the quad maps", False), ("Create the quad maps", False)])
def test_replacing_can_be_cancelled_until_the_old_version_goes(monkeypatch: pytest.MonkeyPatch, step: str, stops: bool) -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    remote.trial_free, before = True, dict(remote.graphs)
    newer = plan(remote)
    newer.ontology_ttl = "improved"
    told = cancel_at(monkeypatch, step)
    done = work(lambda: linkeddata.replace(remote, newer, open_tables=True, get=answers))
    assert told[0]["stopping"] is stops and remote.quad_map
    if stops:
        assert done["cancelled"] and done["kept"] and remote.graphs == before
    else:
        assert done["published"] and remote.graphs[BASE + "ontology#"] == "improved" and "already being taken down" in told[0]["why"]


def test_attaching_stops_between_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_attach import Virtuoso, look

    remote = Virtuoso()
    note = attach._note
    monkeypatch.setattr(attach, "_note", lambda r, kind, name: (jobs.cancel("j") if name.endswith(".b") else None, note(r, kind, name))[1])
    source = look(remote, "a", "b", "c")
    with pytest.raises(jobs.Cancelled):
        work(lambda: attach.attach(remote, source))
    assert set(remote.attached) == {"far.app.a", "far.app.b"} == set(attach.ours(remote))


# --- over HTTP ----------------------------------------------------------------------------------------------


def test_the_page_can_cancel_a_request_while_it_holds_the_session(shop, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    slow = Slow()

    def handler(_: dict) -> dict:
        with server.SESSION.lock:
            jobs.Connection(slow).cursor().execute("slow")
        return {}

    monkeypatch.setitem(server.ROUTES, "/api/slow", handler)
    http_server = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=http_server.serve_forever, daemon=True).start()

    def post(path: str) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", http_server.server_port, timeout=8)
        c.request("POST", path, "{}", {"Host": "localhost", "X-Requested-With": "odbc-demo", "X-Job": "page-1"})
        r = c.getresponse()
        return r.status, json.loads(r.read())

    came: list = []
    thread = threading.Thread(target=lambda: came.append(post("/api/slow")))
    thread.start()
    until(lambda: slow.ran)
    assert post("/api/cancel") == (200, {"stopping": True, "waits": False, "deaf": False})
    thread.join(4)
    http_server.shutdown()
    http_server.server_close()
    assert came == [(409, {"error": "Cancelled.", "kind": "Cancelled"})] and server.SESSION.lock.acquire(blocking=False)
    server.SESSION.lock.release()
