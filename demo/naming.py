"""Column and table names as plain words, however the database spells them.

``fname``, ``FirstName``, ``FIRST_NM`` and ``cust_firstname`` all mean "first name". What reads names to tell what a table
describes works on these words, so that it finds the same in any source. Nothing here decides anything by itself.
"""

from __future__ import annotations

import re

# Short and other forms of a word.
_WORDS = {
    "fname": "first name", "firstnm": "first name", "forename": "first name", "forenames": "first name", "lname": "last name", "lastnm": "last name", "surname": "last name",
    "mname": "middle name", "fullname": "full name", "nm": "name", "nme": "name",
    "org": "organization", "organisation": "organization", "firm": "company", "comp": "company", "corporation": "company",
    "rep": "representative", "mgr": "manager", "attn": "contact",
    "tel": "phone", "telephone": "phone", "telno": "phone", "ph": "phone", "cell": "mobile", "addr": "address", "zip": "postal code", "zipcode": "postal code", "postcode": "postal code",
    "dob": "birth date", "birthdate": "birth date", "dateofbirth": "birth date", "mail": "email",
}
_PHRASES = (("given name", "first name"), ("family name", "last name"), ("business name", "company name"), ("e email", "email"), ("post code", "postal code"),
            ("postal code code", "postal code"), ("date of birth", "birth date"), (" number", ""), (" no", ""), (" num", ""))
# What names written without a break, such as companyname, are made of.
_PARTS = {*_WORDS, "first", "last", "middle", "full", "given", "family", "name", "company", "organization", "employer", "business", "contact", "person", "owner", "manager",
          "representative", "sales", "phone", "mobile", "fax", "email", "address", "street", "city", "region", "state", "country", "postal", "post", "code", "title", "job", "birth",
          "date", "home", "work", "no", "num", "number", "id", "customer", "cust", "client", "supplier", "vendor", "employee", "author", "user", "member"}
# Words that say which of two things a column is about, so they are never taken off as a mere prefix.
TELLING = {"contact", "person", "owner", "manager", "representative", "company", "organization", "employer", "first", "last", "middle", "full", "home", "work", "birth", "postal", "job"}

PEOPLE = {"person", "contact", "employee", "author", "member", "student", "teacher", "patient", "doctor", "lead", "user", "subscriber", "applicant", "candidate", "instructor", "staff"}
COMPANIES = {"company", "organization", "supplier", "vendor", "manufacturer", "manufact", "shipper", "distributor", "carrier", "publisher", "employer", "firm", "agency"}
# These may be either: only what else the table has can tell.
EITHER = {"customer", "client", "account", "partner", "buyer", "seller"}


def _split(token: str, parts: set[str]) -> list[str]:
    """*token* as the known words it is made of, the fewest there are, or as it is."""
    best: list[list[str] | None] = [[]] + [None] * len(token)
    for end in range(1, len(token) + 1):
        for start in range(end):
            before = best[start]
            if before is not None and token[start:end] in parts and (best[end] is None or len(before) + 1 < len(best[end] or [])):
                best[end] = [*before, token[start:end]]
    return best[-1] or [token]


def words(name: str, also: set[str] | frozenset[str] = frozenset()) -> str:
    """*name* in plain words. *also* are further words it may run together, such as the table's."""
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)).lower()
    tokens = [p for t in re.findall(r"[^\W\d_]+|\d+", spaced) for p in ([t] if t in _WORDS else _split(t, _PARTS | also))]
    out = " ".join(_WORDS.get(t, t) for t in tokens)
    for said, plain in _PHRASES:
        out = re.sub(rf"(?<!\S){said.strip()}(?!\S)" if not said.startswith(" ") else rf"(?<=\S){said}$", plain, out)
    return re.sub(r"(?<=\D) 1$", "", " ".join(out.split()))


def table_word(name: str) -> str:
    """The last word of a table's name, in the singular: what a row of it is called."""
    last = (words(name).split() or [""])[-1]
    if last.endswith("ies") and len(last) > 4:
        return last[:-3] + "y"
    return "person" if last == "people" else last[:-1] if last.endswith("s") and not last.endswith(("ss", "us", "is")) else last


def columns(table: str, names: list[str]) -> dict[str, str]:
    """Each of a table's column names in plain words, without the prefix that only repeats which table it is in."""
    own = table_word(table)
    plain = {n: words(n, {own} if len(own) > 3 else frozenset()) for n in names}
    # A code that every column begins with, as in C_NAME, C_PHONE.
    starts = {p.split(" ")[0] for p in plain.values()}
    code = next(iter(starts)) if len(plain) > 2 and len(starts) == 1 and all(" " in p for p in plain.values()) else ""
    drop = {w for w in (code, own, "cust" if own == "customer" else "") if w and w not in TELLING}
    out = {n: p.split(" ", 1)[1] if " " in p and p.split(" ")[0] in drop else p for n, p in plain.items()}
    if {"first", "last"} <= set(out.values()):
        out = {n: f"{p} name" if p in ("first", "last") else p for n, p in out.items()}
    return out


def usually(table: str) -> str:
    """"person" or "organization" if a table's name says so, "either" if it could be both, else nothing."""
    word = table_word(table)
    return "person" if word in PEOPLE else "organization" if word in COMPANIES else "either" if word in EITHER else ""
