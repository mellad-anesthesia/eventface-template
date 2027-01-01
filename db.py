"""تخزين SQLite: أحداث، صور، وجوه (بصمات)، مهام فهرسة، جلسات بحث."""
import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  source_kind TEXT NOT NULL,
  source_ref TEXT NOT NULL,
  threshold REAL NOT NULL DEFAULT 0.40,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS photos(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  name TEXT NOT NULL,
  width INTEGER,
  height INTEGER,
  n_faces INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  error TEXT,
  UNIQUE(event_id, source_id)
);
CREATE INDEX IF NOT EXISTS photos_event ON photos(event_id);
CREATE TABLE IF NOT EXISTS faces(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  photo_id INTEGER NOT NULL,
  event_id TEXT NOT NULL,
  box TEXT NOT NULL,
  det_score REAL NOT NULL,
  emb BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS faces_event ON faces(event_id);
CREATE INDEX IF NOT EXISTS faces_photo ON faces(photo_id);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL,
  state TEXT NOT NULL,
  total INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0,
  faces INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  message TEXT,
  started_at REAL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_event ON jobs(event_id);
CREATE TABLE IF NOT EXISTS sessions(
  token TEXT PRIMARY KEY,
  event_id TEXT NOT NULL,
  photo_ids TEXT NOT NULL,
  expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS stats(
  event_id TEXT NOT NULL,
  day TEXT NOT NULL,
  searches INTEGER NOT NULL DEFAULT 0,
  matches INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(event_id, day)
);
CREATE TABLE IF NOT EXISTS visitors(
  event_id TEXT NOT NULL,
  day TEXT NOT NULL,
  gid TEXT NOT NULL,
  PRIMARY KEY(event_id, day, gid)
);
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS owner_face(
  id INTEGER PRIMARY KEY CHECK (id = 1),
  emb BLOB NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS passkeys(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cred_id TEXT NOT NULL UNIQUE,
  pubkey BLOB NOT NULL,
  sign_count INTEGER NOT NULL DEFAULT 0,
  label TEXT,
  created_at REAL NOT NULL,
  last_used REAL
);
"""


class _ClosingConnection(sqlite3.Connection):
    """`with conn:` يثبّت المعاملة فقط ولا يغلق الاتصال؛ نغلقه هنا فوراً
    كي لا تتراكم صفحات SQLite في الذاكرة مع كل صورة."""

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


class DB:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)
            try:
                c.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass

    def _migrate(self, c):
        """أعمدة المستأجرين: تُضاف لقاعدة قديمة بلا فقدان أي صف."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(events)").fetchall()}
        for name, ddl in (("active", "INTEGER NOT NULL DEFAULT 1"),
                          ("owner_email", "TEXT"),
                          ("pass_hash", "TEXT"),
                          ("phone", "TEXT")):
            if name not in cols:
                c.execute("ALTER TABLE events ADD COLUMN %s %s" % (name, ddl))

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30, factory=_ClosingConnection)
        c.row_factory = sqlite3.Row
        return c

    # ---------- events ----------
    def create_event(self, event_id, name, kind, ref, threshold):
        with self._conn() as c:
            c.execute("INSERT INTO events(id,name,source_kind,source_ref,threshold,created_at) VALUES(?,?,?,?,?,?)",
                      (event_id, name, kind, ref, float(threshold), time.time()))

    def get_event(self, event_id):
        with self._conn() as c:
            row = c.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        return dict(row) if row else None

    def list_events(self):
        with self._conn() as c:
            rows = c.execute(
                "SELECT e.*, "
                " (SELECT COUNT(*) FROM photos p WHERE p.event_id=e.id) AS photos, "
                " (SELECT COUNT(*) FROM faces f WHERE f.event_id=e.id) AS faces "
                "FROM events e ORDER BY e.created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def delete_event(self, event_id):
        with self._conn() as c:
            c.execute("DELETE FROM faces WHERE event_id=?", (event_id,))
            c.execute("DELETE FROM photos WHERE event_id=?", (event_id,))
            c.execute("DELETE FROM jobs WHERE event_id=?", (event_id,))
            c.execute("DELETE FROM events WHERE id=?", (event_id,))

    def set_threshold(self, event_id, value):
        with self._conn() as c:
            c.execute("UPDATE events SET threshold=? WHERE id=?", (float(value), event_id))


    def update_site(self, event_id, name, kind, ref, threshold):
        with self._conn() as c:
            c.execute("UPDATE events SET name=?, source_kind=?, source_ref=?, threshold=? WHERE id=?",
                      (name, kind, ref, float(threshold), event_id))

    def count_photos(self, event_id):
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) AS n FROM photos WHERE event_id=?", (event_id,)).fetchone()["n"])

    def count_faces(self, event_id):
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) AS n FROM faces WHERE event_id=?", (event_id,)).fetchone()["n"])

    # ---------- photos / faces ----------
    def photo_status(self, event_id, source_id):
        with self._conn() as c:
            row = c.execute("SELECT status FROM photos WHERE event_id=? AND source_id=?",
                            (event_id, source_id)).fetchone()
        return row["status"] if row else None

    def upsert_photo(self, event_id, source_id, name, width, height, n_faces, status="ok", error=None):
        with self._conn() as c:
            c.execute(
                "INSERT INTO photos(event_id,source_id,name,width,height,n_faces,status,error) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(event_id,source_id) DO UPDATE SET name=excluded.name, width=excluded.width, "
                "height=excluded.height, n_faces=excluded.n_faces, status=excluded.status, error=excluded.error",
                (event_id, source_id, name, width, height, int(n_faces), status, error))
            row = c.execute("SELECT id FROM photos WHERE event_id=? AND source_id=?",
                            (event_id, source_id)).fetchone()
        return int(row["id"])

    def replace_faces(self, photo_id, event_id, faces):
        """faces: قائمة (Face, embedding)."""
        with self._conn() as c:
            c.execute("DELETE FROM faces WHERE photo_id=?", (photo_id,))
            for face, emb in faces:
                c.execute("INSERT INTO faces(photo_id,event_id,box,det_score,emb) VALUES(?,?,?,?,?)",
                          (photo_id, event_id, json.dumps([round(v, 1) for v in face.box]),
                           float(face.score), emb.astype("float32").tobytes()))

    def latest_photos(self, event_id, limit=12):
        """أحدث الصور الناجحة، للاستخدام في معاينة الصفحة الأولى."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT id, source_id, name FROM photos WHERE event_id=? AND status='ok' "
                "ORDER BY id DESC LIMIT ?", (event_id, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def prune_photos(self, event_id, keep_source_ids):
        keep = set(keep_source_ids)
        with self._conn() as c:
            rows = c.execute("SELECT id, source_id FROM photos WHERE event_id=?", (event_id,)).fetchall()
            gone = [r["id"] for r in rows if r["source_id"] not in keep]
            for pid in gone:
                c.execute("DELETE FROM faces WHERE photo_id=?", (pid,))
                c.execute("DELETE FROM photos WHERE id=?", (pid,))
        return gone

    def photo(self, photo_id):
        with self._conn() as c:
            row = c.execute("SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()
        return dict(row) if row else None

    def photos_by_ids(self, ids):
        if not ids:
            return []
        q = ",".join("?" * len(ids))
        with self._conn() as c:
            rows = c.execute("SELECT * FROM photos WHERE id IN (%s)" % q, tuple(ids)).fetchall()
        return {int(r["id"]): dict(r) for r in rows}

    def event_embeddings(self, event_id):
        """(photo_ids[], matrix Nx128, boxes[]) لكل وجه في الحفل."""
        with self._conn() as c:
            rows = c.execute("SELECT photo_id, box, det_score, emb FROM faces WHERE event_id=?",
                             (event_id,)).fetchall()
        pids, boxes, vecs = [], [], []
        for r in rows:
            pids.append(int(r["photo_id"]))
            boxes.append(r["box"])
            vecs.append(r["emb"])
        import numpy as np
        mat = (np.frombuffer(b"".join(vecs), dtype=np.float32).reshape(len(vecs), -1)
               if vecs else np.zeros((0, 128), dtype=np.float32))
        return pids, mat, boxes

    # ---------- jobs ----------
    def create_job(self, event_id):
        with self._conn() as c:
            cur = c.execute("INSERT INTO jobs(event_id,state,started_at) VALUES(?,?,?)",
                            (event_id, "running", time.time()))
            return int(cur.lastrowid)

    def update_job(self, job_id, **kw):
        if not kw:
            return
        keys = list(kw)
        sets = ", ".join("%s=?" % k for k in keys)
        with self._conn() as c:
            c.execute("UPDATE jobs SET %s WHERE id=?" % sets, tuple(kw[k] for k in keys) + (job_id,))

    def finish_job(self, job_id, state, message=None):
        with self._conn() as c:
            c.execute("UPDATE jobs SET state=?, message=?, finished_at=? WHERE id=?",
                      (state, message, time.time(), job_id))

    def latest_job(self, event_id):
        with self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE event_id=? ORDER BY id DESC LIMIT 1",
                            (event_id,)).fetchone()
        return dict(row) if row else None

    # ---------- guest sessions ----------
    def create_session(self, token, event_id, photo_ids, ttl):
        with self._conn() as c:
            c.execute("INSERT INTO sessions(token,event_id,photo_ids,expires) VALUES(?,?,?,?)",
                      (token, event_id, json.dumps(sorted(int(p) for p in photo_ids)), time.time() + ttl))

    def get_session(self, token):
        with self._conn() as c:
            row = c.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
        if not row:
            return None
        if row["expires"] < time.time():
            return None
        return {"token": row["token"], "event_id": row["event_id"],
                "photo_ids": json.loads(row["photo_ids"]), "expires": row["expires"]}

    def purge_sessions(self):
        with self._conn() as c:
            c.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))

    # ------------------------------------------------------------------ #
    # وجه المالك (قفل الرفع) ومفاتيح المرور (Face ID)
    # ------------------------------------------------------------------ #
    def get_owner_face(self):
        """بصمة وجه المالك، أو None إن لم تُسجّل بعد."""
        import numpy as np
        with self._conn() as c:
            row = c.execute("SELECT emb FROM owner_face WHERE id = 1").fetchone()
        if not row:
            return None
        return np.frombuffer(row["emb"], dtype=np.float32).copy()

    def set_owner_face(self, emb):
        import numpy as np
        b = np.asarray(emb, dtype=np.float32).tobytes()
        with self._conn() as c:
            c.execute("INSERT INTO owner_face(id, emb, created_at) VALUES(1, ?, ?) "
                      "ON CONFLICT(id) DO UPDATE SET emb = excluded.emb, created_at = excluded.created_at",
                      (b, time.time()))

    def clear_owner_face(self):
        with self._conn() as c:
            c.execute("DELETE FROM owner_face")

    def count_passkeys(self):
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) AS n FROM passkeys").fetchone()["n"])

    def list_passkeys(self):
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM passkeys ORDER BY id").fetchall()]

    def get_passkey(self, cred_id):
        with self._conn() as c:
            row = c.execute("SELECT * FROM passkeys WHERE cred_id = ?", (cred_id,)).fetchone()
        return dict(row) if row else None

    def add_passkey(self, cred_id, pubkey, sign_count=0, label=None):
        with self._conn() as c:
            c.execute("INSERT INTO passkeys(cred_id, pubkey, sign_count, label, created_at) "
                      "VALUES(?, ?, ?, ?, ?)",
                      (cred_id, pubkey, int(sign_count or 0), label, time.time()))

    def update_passkey_sign(self, cred_id, sign_count):
        with self._conn() as c:
            c.execute("UPDATE passkeys SET sign_count = ?, last_used = ? WHERE cred_id = ?",
                      (int(sign_count or 0), time.time(), cred_id))

    def delete_passkey(self, cred_id):
        with self._conn() as c:
            c.execute("DELETE FROM passkeys WHERE cred_id = ?", (cred_id,))

    # ------------------------------------------------------------------ #
    # إعدادات بسيطة (كلمة سر اللوحة مثلاً)
    # ------------------------------------------------------------------ #
    def get_setting(self, key, default=None):
        with self._conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key, value):
        with self._conn() as c:
            c.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    # ---------- المستأجرون (المصورون) ----------
    def create_tenant(self, slug, name, email, pass_hash, kind, ref, threshold):
        with self._conn() as c:
            c.execute("INSERT INTO events(id,name,source_kind,source_ref,threshold,created_at,"
                      "active,owner_email,pass_hash) VALUES(?,?,?,?,?,?,?,?,?)",
                      (slug, name, kind, ref, float(threshold), time.time(), 1, email, pass_hash))

    def list_tenants(self):
        with self._conn() as c:
            rows = c.execute(
                "SELECT e.*,"
                " (SELECT COUNT(*) FROM photos p WHERE p.event_id=e.id) AS photos,"
                " (SELECT COUNT(*) FROM faces f WHERE f.event_id=e.id) AS faces"
                " FROM events e WHERE e.owner_email IS NOT NULL ORDER BY e.created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def set_tenant_active(self, slug, active):
        with self._conn() as c:
            c.execute("UPDATE events SET active=? WHERE id=?", (1 if active else 0, slug))

    def set_tenant_folder(self, slug, kind, ref, name=None, threshold=None):
        with self._conn() as c:
            if name and threshold is not None:
                c.execute("UPDATE events SET source_kind=?, source_ref=?, name=?, threshold=? WHERE id=?",
                          (kind, ref, name, float(threshold), slug))
            elif name:
                c.execute("UPDATE events SET source_kind=?, source_ref=?, name=? WHERE id=?",
                          (kind, ref, name, slug))
            else:
                c.execute("UPDATE events SET source_kind=?, source_ref=? WHERE id=?", (kind, ref, slug))

    def set_tenant_password(self, slug, pass_hash):
        with self._conn() as c:
            c.execute("UPDATE events SET pass_hash=? WHERE id=?", (pass_hash, slug))

    def rename_tenant(self, old, new):
        """يغيّر اسم الرابط: المعرّف نفسه، فتنتقل الصور والوجوه والأرقام معه."""
        with self._conn() as c:
            c.execute("UPDATE events SET id=? WHERE id=?", (new, old))
            for table in ("photos", "faces", "jobs", "stats", "visitors"):
                c.execute("UPDATE %s SET event_id=? WHERE event_id=?" % table, (new, old))

    def delete_tenant(self, slug):
        self.delete_event(slug)
        with self._conn() as c:
            c.execute("DELETE FROM stats WHERE event_id=?", (slug,))
            c.execute("DELETE FROM visitors WHERE event_id=?", (slug,))

    # ---------- أرقام لوحة المصوّر ----------
    @staticmethod
    def _since(days):
        return time.strftime("%Y-%m-%d", time.localtime(time.time() - int(days) * 86400))

    def bump_visit(self, event_id, gid):
        day = time.strftime("%Y-%m-%d", time.localtime())
        with self._conn() as c:
            c.execute("INSERT OR IGNORE INTO visitors(event_id,day,gid) VALUES(?,?,?)",
                      (event_id, day, (gid or "anon")[:64]))

    def bump_search(self, event_id):
        self._bump(event_id, "searches")

    def bump_match(self, event_id):
        self._bump(event_id, "matches")

    def _bump(self, event_id, column):
        day = time.strftime("%Y-%m-%d", time.localtime())
        with self._conn() as c:
            c.execute("INSERT INTO stats(event_id,day,%s) VALUES(?,?,1) "
                      "ON CONFLICT(event_id,day) DO UPDATE SET %s=%s+1" % (column, column, column),
                      (event_id, day))

    def stats_for(self, event_id, days=7):
        since = self._since(days)
        with self._conn() as c:
            visits = int(c.execute("SELECT COUNT(*) FROM visitors WHERE event_id=? AND day>=?",
                                   (event_id, since)).fetchone()[0])
            row = c.execute("SELECT COALESCE(SUM(searches),0), COALESCE(SUM(matches),0) "
                            "FROM stats WHERE event_id=? AND day>=?", (event_id, since)).fetchone()
        return {"visits": visits, "searches": int(row[0] or 0), "matches": int(row[1] or 0)}

    def stats_all(self, days=7):
        since = self._since(days)
        out = {}
        with self._conn() as c:
            for r in c.execute("SELECT event_id, SUM(searches), SUM(matches) FROM stats "
                               "WHERE day>=? GROUP BY event_id", (since,)).fetchall():
                out[r[0]] = {"searches": int(r[1] or 0), "matches": int(r[2] or 0), "visits": 0}
            for r in c.execute("SELECT event_id, COUNT(*) FROM visitors WHERE day>=? "
                               "GROUP BY event_id", (since,)).fetchall():
                out.setdefault(r[0], {"searches": 0, "matches": 0, "visits": 0})["visits"] = int(r[1] or 0)
        return out
