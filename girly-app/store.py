"""Girly 🌸 — MongoDB persistence, models, and demo seed data.

The Store keeps exactly the same interface the JSON version had (users,
sessions, audit as list-attributes, same methods, same document keys), so
handlers.py and server.py work unchanged. Documents are stored in the
MongoDB database named by GIRLY_MONGO_DB (default "girly") with the same
fields the Go/JSON versions wrote.

An existing data/girly.json is imported automatically on first run, so no
data is lost when switching to MongoDB.
"""

import json
import os
import threading
from datetime import date, datetime, timedelta, timezone

from auth import hash_password, random_token
from cycle import today_str

AUDIT_LIMIT = 100

DEFAULT_MONGO_URI = "mongodb://localhost:27017"
DEFAULT_MONGO_DB = "girly"


def _load_dotenv(path=None):
    """Load KEY=VALUE pairs from a .env file into the environment.
    Existing environment variables win — .env only fills gaps."""
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip()
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError as err:
        print("[girly] could not read .env:", err)


_load_dotenv()


def day_log(date, flow="", moods=None, symptoms=None, note=""):
    """Build a log entry dict, dropping empty fields (Go's omitempty)."""
    entry = {"date": date}
    if flow:
        entry["flow"] = flow
    if moods:
        entry["moods"] = list(moods)
    if symptoms:
        entry["symptoms"] = list(symptoms)
    if note:
        entry["note"] = note
    return entry


def _merge_unique(a, b):
    out = list(a)
    for v in b:
        if v not in out:
            out.append(v)
    return out


def _now_rfc3339():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, uri=None, db_name=None):
        from pymongo import MongoClient

        self.mu = threading.Lock()
        uri = uri or os.environ.get("GIRLY_MONGO_URI", DEFAULT_MONGO_URI)
        db_name = db_name or os.environ.get("GIRLY_MONGO_DB", DEFAULT_MONGO_DB)
        self.uri = uri
        self.db_name = db_name
        self.client = MongoClient(uri, serverSelectionTimeoutMS=8000)
        self.db = self.client[db_name]
        self.users_col = self.db["users"]
        self.sessions_col = self.db["sessions"]
        self.audit_col = self.db["audit"]
        self.counters_col = self.db["counters"]

    # ---- Persistence ----

    @classmethod
    def load(cls, path):
        """Connect to MongoDB, then import an existing JSON store (path)
        or seed demo data if the database is empty. `path` is kept in the
        signature for compatibility with the JSON-era call sites."""
        s = cls()
        s.client.admin.command("ping")  # fail fast with a clear error
        s._import_or_seed(path)
        return s

    def _import_or_seed(self, path):
        if self.count("users") > 0:
            self._sync_counter()
            self._ensure_indexes()
            return
        # First run against MongoDB — try to carry over an existing JSON store.
        migrated = False
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            users = data.get("users", [])
            sessions = data.get("sessions", [])
            audit = data.get("audit", [])
            if users:
                for u in users:
                    u.pop("_id", None)
                self.users_col.insert_many(users)
                if sessions:
                    self.sessions_col.insert_many([dict(x) for x in sessions])
                if audit:
                    self.audit_col.insert_many([dict(x) for x in audit])
                migrated = True
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        if migrated:
            self.log_audit("system", "migrate", f"Imported {path} into MongoDB ({self.db_name}).")
        else:
            self._seed()
        self._sync_counter()
        self._ensure_indexes()

    def _sync_counter(self):
        """Make sure the user-id counter is past every existing user id."""
        from pymongo import ReturnDocument

        highest = 0
        for u in self.users_col.find({}, {"id": 1}):
            try:
                highest = max(highest, int(u.get("id", 0)))
            except (TypeError, ValueError):
                pass
        doc = self.counters_col.find_one_and_update(
            {"_id": "user_id"},
            {"$max": {"seq": highest}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if int(doc["seq"]) < highest:
            self.counters_col.update_one({"_id": "user_id"}, {"$set": {"seq": highest}})

    def _ensure_indexes(self):
        """Unique keys that keep the document ids and logins sound."""
        self.users_col.create_index("id", unique=True)
        self.users_col.create_index("email", unique=True)
        self.sessions_col.create_index("token", unique=True)

    def save(self):
        """Kept for interface compatibility — MongoDB persists on write."""

    def _next_id(self):
        from pymongo import ReturnDocument

        doc = self.counters_col.find_one_and_update(
            {"_id": "user_id"},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(doc["seq"])

    # ---- List-attribute views (handlers.py reads store.users etc.) ----

    @property
    def users(self):
        return list(self.users_col.find({}, {"_id": 0}))

    @property
    def sessions(self):
        return list(self.sessions_col.find({}, {"_id": 0}))

    @property
    def audit(self):
        return list(self.audit_col.find({}, {"_id": 0}))

    def count(self, collection):
        return self.db[collection].count_documents({})

    # ---- Mutations (all lock internally) ----

    def add_user(self, user):
        with self.mu:
            user["id"] = str(self._next_id())
            self.users_col.insert_one(dict(user))
            user.pop("_id", None)
            return user

    def user_by_email(self, email):
        return self.users_col.find_one({"email": email}, {"_id": 0})

    def user_by_id(self, id):
        return self.users_col.find_one({"id": id}, {"_id": 0})

    def update_user(self, id, fn):
        with self.mu:
            u = self.users_col.find_one({"id": id})
            if not u:
                return None
            fn(u)
            u.pop("_id", None)
            self.users_col.replace_one({"id": id}, u)
            return u

    def delete_user(self, id):
        with self.mu:
            res = self.users_col.delete_one({"id": id})
            # drop their sessions too
            self.sessions_col.delete_many({"user_id": id})
            return res

    def create_session(self, token, user_id):
        with self.mu:
            self.sessions_col.insert_one(
                {"token": token, "user_id": user_id, "created_at": today_str()}
            )
            return token

    def user_for_token(self, token):
        sess = self.sessions_col.find_one({"token": token})
        if not sess:
            return None
        return self.users_col.find_one({"id": sess.get("user_id")}, {"_id": 0})

    def revoke_sessions(self, user_id):
        with self.mu:
            self.sessions_col.delete_many({"user_id": user_id})

    def revoke_sessions_except(self, user_id, keep_token):
        """Drop all of a user's sessions except one (used after a password
        change, so the device making the change stays signed in)."""
        with self.mu:
            self.sessions_col.delete_many(
                {"user_id": user_id, "token": {"$ne": keep_token}}
            )

    def revoke_session_by_token(self, token):
        with self.mu:
            self.sessions_col.delete_one({"token": token})

    def count_sessions(self, user_id):
        return self.sessions_col.count_documents({"user_id": user_id})

    def log_audit(self, actor, action, detail):
        with self.mu:
            self.audit_col.insert_one(
                {"time": _now_rfc3339(), "actor": actor, "action": action, "detail": detail}
            )
            # keep the most recent AUDIT_LIMIT entries
            total = self.audit_col.count_documents({})
            if total > AUDIT_LIMIT:
                oldest = list(
                    self.audit_col.find({}, {"_id": 1})
                    .sort("time", 1)
                    .limit(total - AUDIT_LIMIT)
                )
                self.audit_col.delete_many({"_id": {"$in": [d["_id"] for d in oldest]}})

    # ---- Cycle log helpers ----

    def add_period_start(self, user_id, date_str):
        def fn(u):
            starts = u.setdefault("period_starts", [])
            if date_str not in starts:
                starts.append(date_str)
                starts.sort()
            # new period start implies tracking mode
            u["mode"] = "tracking"

        return self.update_user(user_id, fn)

    def upsert_log(self, user_id, log):
        """Merge a daily log entry with anything already stored for that date."""

        def fn(u):
            logs = u.setdefault("logs", [])
            for existing in logs:
                if existing.get("date") == log["date"]:
                    if log.get("flow"):
                        existing["flow"] = log["flow"]
                    existing["moods"] = _merge_unique(existing.get("moods", []), log.get("moods", []))
                    existing["symptoms"] = _merge_unique(
                        existing.get("symptoms", []), log.get("symptoms", [])
                    )
                    if log.get("note"):
                        existing["note"] = log["note"]
                    return
            logs.append(log)
            logs.sort(key=lambda l: l.get("date", ""))

        return self.update_user(user_id, fn)

    # ---- Seed ----

    def _seed(self):
        now = date.today()

        def d(days_ago):
            return (now - timedelta(days=days_ago)).strftime("%Y-%m-%d")

        def new_user(name, email, password, dob, bio_sex, mode, role, period_len, starts=None, logs=None):
            salt = random_token(16)
            return {
                "name": name,
                "email": email,
                "salt": salt,
                "password_hash": hash_password(password, salt),
                "dob": dob,
                "bio_sex": bio_sex,
                "mode": mode,
                "role": role,
                "period_length": period_len,
                "period_starts": list(starts or []),
                "logs": list(logs or []),
                "created_at": d(30),
            }

        maya = new_user(
            "Maya Lin", "maya@example.com", "password123", "2005-04-12", "female",
            "tracking", "user", 5,
            [d(80), d(52), d(23)],  # last start 23 days ago → Day 24
            [
                day_log(d(1), moods=["Calm"], symptoms=["Tender breasts"]),
                day_log(d(23), "medium", moods=["Tired"], symptoms=["Cramps"]),
                day_log(d(22), "heavy", symptoms=["Cramps", "Backache"]),
                day_log(d(21), "medium"),
                day_log(d(20), "light"),
                day_log(d(19), "spotting"),
            ],
        )

        chloe = new_user(
            "Chloe Vance", "chloe.v@example.com", "password123", "2012-08-30",
            "prefer_not_to_say", "learn", "user", 5,
        )

        sarah = new_user(
            "Sarah Jenkins", "sarah.j@example.com", "password123", "1998-11-02", "female",
            "tracking", "user", 6,
            [d(64), d(35), d(6)],
            [day_log(d(6), "medium"), day_log(d(5), "heavy")],
        )

        elena = new_user(
            "Elena Rostova", "elena.r@example.com", "password123", "2001-02-17", "female",
            "tracking", "user", 4,
            [d(75), d(47), d(19)],
            [day_log(d(19), "light")],
        )

        admin = new_user(
            "Root Ops", "admin@girly.app", "admin123", "1990-01-01",
            "prefer_not_to_say", "tracking", "admin", 5,
        )

        self.users_col.insert_many([maya, chloe, sarah, elena, admin])
        for i, u in enumerate([maya, chloe, sarah, elena, admin]):
            u["id"] = str(i + 1)
            self.users_col.update_one({"email": u["email"]}, {"$set": {"id": u["id"]}})
        self.counters_col.update_one(
            {"_id": "user_id"}, {"$set": {"seq": 5}}, upsert=True
        )
        self.audit_col.insert_one(
            {
                "time": _now_rfc3339(),
                "actor": "system",
                "action": "seed",
                "detail": "Demo member directory initialised with 4 accounts + root operator.",
            }
        )
