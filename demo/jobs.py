"""Stopping work that is under way, when the person who asked for it wants it stopped.

Each request of the page is a job. Cancelling one stops the statement it is running, by ``SQLCancel``, and whatever it would have done
next. Two things are never cut off in the middle:

* a change to a server, which could be left half made (``whole``). It is let finish, and the job stops before the next one;
* work that has gone too far to turn back (``commit``), such as putting up new views once the old ones are down.

Virtuoso's ODBC driver is never sent a cancel: it answers one from another thread by ending the whole process (``GPF: Dksestcp.c``, seen
every time with 08.03). A job that is using it stops before its next statement instead.

``Cancelled`` is not an ``Exception``, so that no handler on the way takes it for a failure to be noted and passed over. It is raised once:
the clean-up that it sets off runs to its end.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pyodbc


class Cancelled(BaseException):
    def __str__(self) -> str:
        return "Cancelled."


class Job:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.asked = False  # to stop
        self.told = False  # Cancelled was raised, so what runs from here on is clean-up
        self.whole = 0
        self.too_late = ""  # why it can no longer be stopped
        self.cursor: Any = None  # of the statement that is running, if its driver can stop one
        self.deaf = False  # one is running that cannot be stopped

    def cancel(self) -> dict[str, Any]:
        with self.lock:
            if self.too_late:
                return {"stopping": False, "why": self.too_late}
            self.asked = True
            running = self.cursor if not self.whole and not self.told else None
            waits, deaf = bool(self.whole), self.deaf
        if running is not None:  # a driver may answer only once the statement is over
            threading.Thread(target=_stop, args=(running,), daemon=True).start()
        return {"stopping": True, "waits": waits, "deaf": deaf and not waits}

    def checkpoint(self) -> None:
        """A place where stopping leaves nothing half done."""
        with self.lock:
            if not self.asked or self.told or self.too_late:
                return
            self.told = True
        raise Cancelled


def _stop(cursor: Any) -> None:
    try:
        cursor.cancel()
    except pyodbc.Error:  # it had just ended, or the driver has no such call
        pass


_here = threading.local()
_running: dict[str, Job] = {}


def _job() -> Job | None:
    return getattr(_here, "job", None)


@contextmanager
def job(name: str) -> Iterator[Job]:
    """Do what the page calls *name*, in this thread, so that it can be cancelled by that name."""
    mine = Job()
    if name:
        _running[name] = mine
    _here.job = mine
    try:
        yield mine
    finally:
        _here.job = None
        _running.pop(name, None)


def cancel(name: str) -> dict[str, Any]:
    found = _running.get(name)
    return found.cancel() if found else {"stopping": False, "why": "It has just finished."}


def checkpoint() -> None:
    if (mine := _job()) is not None:
        mine.checkpoint()


def cancelled() -> bool:
    """Whether this job was stopped, and is only cleaning up or finishing off."""
    mine = _job()
    return mine is not None and mine.told


@contextmanager
def whole() -> Iterator[None]:
    """No statement in here is cut off, and nothing stops but at a checkpoint."""
    mine = _job()
    if mine is None:
        yield
        return
    with mine.lock:
        mine.whole += 1
    try:
        yield
    finally:
        with mine.lock:
            mine.whole -= 1


@contextmanager
def commit(why: str, check: bool = True) -> Iterator[None]:
    """There is no way back from here: *why* is what someone who cancels is told. Stops now if they already have, unless *check* is off."""
    mine = _job()
    if mine is None:
        yield
        return
    with mine.lock:
        if check and mine.asked and not mine.told and not mine.too_late:
            mine.told = True
            raise Cancelled
        before, mine.too_late = mine.too_late, why
    try:
        yield
    finally:
        with mine.lock:
            mine.too_late = before


# --- a connection whose statements can be stopped ---------------------------------------------------------

_WORK = {"execute", "executemany", "fetchall", "fetchone", "fetchmany", "nextset", "tables", "columns", "primaryKeys", "foreignKeys", "statistics", "rowIdColumns",
         "rowVerColumns", "procedures", "procedureColumns", "getTypeInfo"}


class Cursor:
    def __init__(self, cursor: Any, connection: Any, stoppable: bool) -> None:
        self.__dict__.update(_cursor=cursor, _connection=connection, _stoppable=stoppable)

    def cancel(self) -> None:
        if self._stoppable:
            self._cursor.cancel()

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._cursor, name)
        return (lambda *args, **more: self._run(found, *args, **more)) if name in _WORK else found

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._cursor, name, value)

    def __iter__(self) -> Iterator[Any]:
        while (row := self.fetchone()) is not None:
            yield row

    def _run(self, call: Callable[..., Any], *args: Any, **more: Any) -> Any:
        mine = _job()
        if mine is None:
            result = call(*args, **more)
        else:
            if not mine.whole:
                mine.checkpoint()
            with mine.lock:
                before = mine.cursor, mine.deaf
                mine.cursor, mine.deaf = (self._cursor, False) if self._stoppable else (None, True)
            try:
                result = call(*args, **more)
            except pyodbc.Error:
                if not mine.whole:
                    try:
                        mine.checkpoint()  # it failed because it was stopped, whatever the driver calls that
                    except Cancelled:
                        self._end_transaction()
                        raise
                raise
            finally:
                with mine.lock:
                    mine.cursor, mine.deaf = before
        return self if result is self._cursor else result

    def _end_transaction(self) -> None:
        """A stopped statement leaves some sources refusing every other until the transaction ends."""
        try:
            if not self._connection.autocommit:
                self._connection.rollback()
        except pyodbc.Error:
            pass


class Connection:
    def __init__(self, connection: Any) -> None:
        try:
            driver = str(connection.getinfo(pyodbc.SQL_DRIVER_NAME)) + str(connection.getinfo(pyodbc.SQL_DBMS_NAME))
        except (pyodbc.Error, AttributeError):
            driver = "virt"  # not known, so not risked
        self.__dict__.update(_connection=connection, _stoppable="virt" not in driver.casefold())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._connection, name, value)

    def cursor(self) -> Cursor:
        return Cursor(self._connection.cursor(), self._connection, self._stoppable)
