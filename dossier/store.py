import os
import fcntl
import json
import re
import unicodedata
from contextlib import contextmanager
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from uuid import uuid4

import duckdb


def normalize(value):
    return " ".join("".join(
        c for c in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(c)
    ).split())


def mailbox(value):
    """Split a display-name address while preserving a plain email as given."""
    match = re.fullmatch(r"([^<>]*)<([^<>\s]+@[^<>\s]+)>", value.strip())
    if match:
        return match[1].strip().strip('"').strip(), match[2]
    return "", value.strip()


def due_date(value):
    today = date.today()
    value = value.lower()
    if value in ("today", "tomorrow"):
        return today + timedelta(days=int(value == "tomorrow"))
    names = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    if value in names:
        return today + timedelta(days=(names.index(value) - today.weekday()) % 7)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("Use YYYY-MM-DD, today, tomorrow, or a weekday.") from None


class Store:
    @contextmanager
    def transaction(self):
        home = Path(os.environ.get("DOSSIER_HOME", "~/data/dossier")).expanduser()
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (home / "dossier.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with duckdb.connect(str(home / "dossier.duckdb")) as db:
                db.begin()
                try:
                    db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
                    version = db.execute("SELECT max(version) FROM schema_version").fetchone()[0]
                    if version is None:
                        db.execute("""
                            CREATE TABLE records (id VARCHAR PRIMARY KEY, kind VARCHAR,
                                data JSON, archived BOOLEAN DEFAULT false, version INTEGER DEFAULT 1,
                                created TIMESTAMPTZ DEFAULT current_timestamp);
                            CREATE TABLE events (stamp TIMESTAMPTZ DEFAULT current_timestamp,
                                category VARCHAR, request VARCHAR, source VARCHAR,
                                operation VARCHAR, outcome VARCHAR, ids JSON);
                            INSERT INTO schema_version VALUES (1);
                        """)
                    if version is not None and version > 1:
                        raise RuntimeError("This database requires a newer version of Dossier.")
                    yield db
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise

    @staticmethod
    def rows(db, kind, archived=False):
        return [dict(json.loads(data), id=key, version=version, created=str(created))
                for key, data, version, created in db.execute(
                    "SELECT id,data,version,CAST(created AS VARCHAR) FROM records WHERE kind=? AND archived=? ORDER BY created DESC,id",
                    [kind, archived]).fetchall()]

    @staticmethod
    def add(db, kind, data):
        key = uuid4().hex
        db.execute("INSERT INTO records (id,kind,data) VALUES (?,?,?)", [key, kind, json.dumps(data)])
        return key

    @staticmethod
    def update(db, row, data, archived=False):
        db.execute("UPDATE records SET data=?,archived=?,version=version+1 WHERE id=?",
                   [json.dumps(data), archived, row["id"]])

    @staticmethod
    def event(db, category, request, source, operation, outcome, ids=()):
        db.execute("INSERT INTO events(category,request,source,operation,outcome,ids) VALUES (?,?,?,?,?,?)",
                   [category, request, source, operation, outcome, json.dumps(ids)])

    def matches(self, db, kind, query, broad=False):
        _, address = mailbox(query)
        query = normalize(query)
        if not query:
            return []
        rows = self.rows(db, kind)
        exact_id = [row for row in rows if row["id"] == query]
        emails = [row for row in rows if normalize(mailbox(row.get("email", ""))[1]) == normalize(address) and address]
        if exact_id or len(emails) == 1:
            return exact_id or emails
        orgs = {row["id"]: row["name"] for row in self.rows(db, "org")}
        ranked = []
        for row in rows:
            name = normalize(row.get("name", row.get("title", "")))
            org = orgs.get(row.get("org"), "")
            target = normalize(name + " " + org)
            words = [word for word in re.findall(r"[\w@.+'-]+", query) if word != "at"]
            score = SequenceMatcher(None, query, name).ratio()
            if row in emails or query == name:
                score = 4
            elif name.split() and query == name.split()[0]:
                score = 3
            elif words and all(any(token.startswith(word) for token in target.split()) for word in words):
                score = 2
            elif len(query) < 4 or score < .78:
                continue
            ranked.append((score, dict(row, organization=org)))
        ranked.sort(key=lambda item: (-item[0], item[1].get("name", "").casefold(), item[1]["id"]))
        if not broad and ranked and ranked[0][0] >= 3:
            best = [row for score, row in ranked if score == ranked[0][0]]
            if len(best) == 1:
                return best
        return [row for _, row in ranked]

    def detail(self, db, row):
        key = row["id"]
        result = dict(row)
        for kind in ("interaction", "followup", "opportunity", "draft"):
            result[kind + "s"] = [item for item in self.rows(db, kind)
                                  if not item.get("completed") and key in (item.get("person"), item.get("org"),
                                             item.get("opportunity"))]
        if row.get("org"):
            result["organization"] = next((org["name"] for org in self.rows(db, "org")
                                          if org["id"] == row["org"]), "")
        return result
