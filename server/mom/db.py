"""SQLite store (WAL). One connection per call, short transactions: safe from the event loop and from the summarizer thread."""
import json, os, sqlite3, threading, time
from contextlib import contextmanager
from . import config as C

_lock = threading.Lock()
SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
  id TEXT PRIMARY KEY, meeting_url TEXT, url_key TEXT, lang TEXT, state TEXT, created REAL, started REAL, ended REAL,
  requested_by TEXT, bot_id TEXT, bot_state TEXT, t0_ms REAL, error TEXT, note TEXT,
  transcript TEXT, summary TEXT, summary_model TEXT, asr_status TEXT DEFAULT 'ok', updated REAL);
CREATE INDEX IF NOT EXISTS meetings_url ON meetings(url_key, state);
CREATE INDEX IF NOT EXISTS meetings_user ON meetings(requested_by, created);
CREATE TABLE IF NOT EXISTS participants (meeting_id TEXT, puid TEXT, name TEXT, PRIMARY KEY (meeting_id, puid));
CREATE TABLE IF NOT EXISTS live (meeting_id TEXT, puid TEXT, t0 REAL, t1 REAL, text TEXT);
CREATE INDEX IF NOT EXISTS live_m ON live(meeting_id, t0);
CREATE TABLE IF NOT EXISTS segments (meeting_id TEXT, t0 REAL, t1 REAL, speaker TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS segments_m ON segments(meeting_id, t0);
CREATE TABLE IF NOT EXISTS events (meeting_id TEXT, ts REAL, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS tracks (meeting_id TEXT, puid TEXT, lang TEXT, PRIMARY KEY (meeting_id, puid));
CREATE TABLE IF NOT EXISTS prefs (user TEXT PRIMARY KEY, auto INTEGER DEFAULT 0, updated REAL);
CREATE TABLE IF NOT EXISTS schedules (user TEXT, url_key TEXT, meeting_url TEXT, title TEXT, start REAL, end REAL, invited TEXT,
  state TEXT DEFAULT 'pending', mid TEXT, detail TEXT, updated REAL, PRIMARY KEY (user, url_key, start));
CREATE INDEX IF NOT EXISTS schedules_due ON schedules(state, start);
CREATE TABLE IF NOT EXISTS ticks (meeting_id TEXT, task TEXT, by TEXT, at REAL, PRIMARY KEY (meeting_id, task));
CREATE TABLE IF NOT EXISTS backups (meeting_id TEXT PRIMARY KEY, blob TEXT, size INTEGER, at REAL);
"""
NEW_COLS = {"meetings": [("title", "TEXT"), ("source", "TEXT DEFAULT 'manual'"), ("invited", "TEXT"), ("viewers", "TEXT"), ("recording", "INTEGER DEFAULT 0"),
                         ("record", "INTEGER DEFAULT 1"), ("video", "INTEGER DEFAULT 0")],
            "prefs": [("record", "INTEGER DEFAULT 1")]}
ACTIVE = ("joining", "waiting", "recording")
OPEN = ACTIVE + ("finalizing", "summarizing")

def init():
    os.makedirs(C.DATA, mode=0o700, exist_ok=True); os.makedirs(C.AUDIO_DIR, mode=0o700, exist_ok=True)
    with conn() as c:
        c.executescript(SCHEMA)
        for table, cols in NEW_COLS.items():                     # older databases: add the new columns in place
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            for name, typ in cols:
                if name not in have: c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")

@contextmanager
def conn():
    with _lock:
        c = sqlite3.connect(C.DB_PATH, timeout=30); c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA synchronous=NORMAL")
        try:
            yield c; c.commit()
        finally:
            c.close()

def get(mid):
    with conn() as c:
        r = c.execute("SELECT * FROM meetings WHERE id=?", (mid,)).fetchone()
    return dict(r) if r else None

def update(mid, **kw):
    kw["updated"] = time.time()
    with conn() as c:
        c.execute(f"UPDATE meetings SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), mid))

def insert(m: dict):
    m = dict(m, updated=time.time())
    with conn() as c:
        c.execute(f"INSERT INTO meetings ({', '.join(m)}) VALUES ({', '.join('?' * len(m))})", tuple(m.values()))

def event(mid, kind, detail=""):
    with conn() as c: c.execute("INSERT INTO events VALUES (?,?,?,?)", (mid, time.time(), kind, str(detail)[:500]))

def find_open_by_url(url_key):
    with conn() as c:
        r = c.execute(f"SELECT * FROM meetings WHERE url_key=? AND state IN ({','.join('?' * len(ACTIVE))}) ORDER BY created DESC LIMIT 1", (url_key, *ACTIVE)).fetchone()
    return dict(r) if r else None

def latest_by_url(url_key):
    with conn() as c:
        r = c.execute("SELECT * FROM meetings WHERE url_key=? ORDER BY created DESC LIMIT 1", (url_key,)).fetchone()
    return dict(r) if r else None

def recent_unjoined_by_url(url_key, since):
    """attempts on this link that never got into the call (failed / join_failed, never recorded)"""
    with conn() as c:
        return [dict(r) for r in c.execute("""SELECT * FROM meetings WHERE url_key=? AND created >= ? AND state IN ('failed','join_failed')
                                              AND started IS NULL""", (url_key, since))]

def count_attempts(url_key, user, since):
    """auto-join attempts by this user on this link since `since` (the first knock + retries)"""
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM meetings WHERE url_key=? AND requested_by=? AND source='auto' AND created >= ?",
                         (url_key, user, since)).fetchone()[0]

def count_active():
    with conn() as c:
        return c.execute(f"SELECT COUNT(*) FROM meetings WHERE state IN ({','.join('?' * len(ACTIVE))})", ACTIVE).fetchone()[0]

def by_state(states):
    with conn() as c:
        return [dict(r) for r in c.execute(f"SELECT * FROM meetings WHERE state IN ({','.join('?' * len(states))})", tuple(states))]

def list_for(user, limit=50, tidy=False):
    """tidy: leave out older meetings without minutes (never joined, stopped early); the last day stays complete, for status lookups"""
    if tidy:
        keep = lambda m: (m.get("summary") or "").strip() or m["created"] > time.time() - 86400
        return [m for m in list_for(user, 2000) if keep(m)][:limit]
    with conn() as c:
        if user is None:
            rows = c.execute("SELECT * FROM meetings ORDER BY created DESC LIMIT ?", (limit,))
        else:
            pat = "%," + user.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + ",%"      # escape LIKE wildcards in the email
            rows = c.execute("""SELECT * FROM meetings WHERE requested_by=? OR (',' || COALESCE(viewers, '') || ',') LIKE ? ESCAPE '\\'
                                ORDER BY created DESC LIMIT ?""", (user, pat, limit))       # meetings they sent M.O.M to, or joined in on
        return [dict(r) for r in rows]

def set_participant(mid, puid, name):
    with conn() as c: c.execute("INSERT INTO participants VALUES (?,?,?) ON CONFLICT(meeting_id, puid) DO UPDATE SET name=excluded.name", (mid, puid, name))

def set_track_lang(mid, puid, lang):
    with conn() as c: c.execute("INSERT INTO tracks VALUES (?,?,?) ON CONFLICT(meeting_id, puid) DO UPDATE SET lang=excluded.lang", (mid, puid, lang))

def track_lang(mid, puid):
    with conn() as c:
        r = c.execute("SELECT lang FROM tracks WHERE meeting_id=? AND puid=?", (mid, puid)).fetchone()
    return r[0] if r else None

def participants(mid):
    with conn() as c: return {r["puid"]: r["name"] for r in c.execute("SELECT puid, name FROM participants WHERE meeting_id=?", (mid,))}

def add_live(mid, puid, t0, t1, text):
    with conn() as c: c.execute("INSERT INTO live VALUES (?,?,?,?,?)", (mid, puid, t0, t1, text))

def live(mid, limit=400):
    with conn() as c:
        return [dict(r) for r in c.execute("SELECT puid, t0, t1, text FROM live WHERE meeting_id=? ORDER BY t0 DESC LIMIT ?", (mid, limit))][::-1]

def _like(s): return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

def browse(user, show="meetings", q="", limit=50):
    """the meetings page: 'meetings' = those with minutes, 'live' = in progress; q searches
    title, requester, people and minutes. user None = admin (all meetings)"""
    where, a = [], []
    if user is not None:
        where.append("(requested_by=? OR (',' || COALESCE(viewers, '') || ',') LIKE ? ESCAPE '\\')"); a += [user, f"%,{_like(user)},%"]
    if show == "live": where.append(f"state IN ({','.join('?' * len(OPEN))})"); a += OPEN
    else: where.append("TRIM(COALESCE(summary, ''))<>''")
    if q:
        p = f"%{_like(q)}%"; a += [p] * 4
        where.append("(title LIKE ? ESCAPE '\\' OR requested_by LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' OR id IN (SELECT meeting_id FROM participants WHERE name LIKE ? ESCAPE '\\'))")
    with conn() as c:
        return [dict(r) for r in c.execute(f"SELECT * FROM meetings WHERE {' AND '.join(where)} ORDER BY COALESCE(started, created) DESC LIMIT ?", (*a, limit))]

def ticks(mid):
    with conn() as c: return {r["task"]: r["by"] for r in c.execute("SELECT task, by FROM ticks WHERE meeting_id=?", (mid,))}

def set_tick(mid, task, by, done):
    with conn() as c:
        if done: c.execute("INSERT OR REPLACE INTO ticks VALUES (?,?,?,?)", (mid, task, by, time.time()))
        else: c.execute("DELETE FROM ticks WHERE meeting_id=? AND task=?", (mid, task))

def set_segments(mid, segs):
    with conn() as c:
        c.execute("DELETE FROM segments WHERE meeting_id=?", (mid,))
        c.executemany("INSERT INTO segments VALUES (?,?,?,?,?)", [(mid, s["t0"], s["t1"], s["speaker"], s["text"]) for s in segs])

def purge_older_than(cutoff_ts):
    """delete every trace of meetings created before cutoff_ts (rows in all tables); returns their ids"""
    with conn() as c:
        ids = [r[0] for r in c.execute(f"SELECT id FROM meetings WHERE created < ? AND state NOT IN ({','.join('?' * len(OPEN))})", (cutoff_ts, *OPEN))]
        c.execute("DELETE FROM schedules WHERE end < ?", (cutoff_ts,))
        for t in ("participants", "live", "segments", "events", "tracks", "ticks", "backups"):
            c.executemany(f"DELETE FROM {t} WHERE meeting_id=?", [(i,) for i in ids])
        c.executemany("DELETE FROM meetings WHERE id=?", [(i,) for i in ids])
    return ids

def segments(mid):
    with conn() as c: return [dict(r) for r in c.execute("SELECT t0, t1, speaker, text FROM segments WHERE meeting_id=? ORDER BY t0", (mid,))]

def promote_recording(mid):
    """joining/waiting -> recording, only from those states (never undoes a stop or a finalize)"""
    with conn() as c:
        c.execute("UPDATE meetings SET state='recording', started=COALESCE(started, ?), updated=? WHERE id=? AND state IN ('joining','waiting')",
                  (time.time(), time.time(), mid))

def add_viewer(mid, user):
    with conn() as c:
        r = c.execute("SELECT viewers, requested_by FROM meetings WHERE id=?", (mid,)).fetchone()
        if not r or not user or user == r["requested_by"]: return
        v = [x for x in (r["viewers"] or "").split(",") if x]
        if user not in v: c.execute("UPDATE meetings SET viewers=? WHERE id=?", (",".join(v + [user]), mid))

# ---- auto-join ----
def get_pref(user):
    with conn() as c:
        r = c.execute("SELECT auto FROM prefs WHERE user=?", (user,)).fetchone()
    return bool(r and r[0])

def get_prefs(user):
    """{"auto": bool, "record": bool}; record defaults to on"""
    with conn() as c:
        r = c.execute("SELECT auto, record FROM prefs WHERE user=?", (user,)).fetchone()
    return {"auto": bool(r and r["auto"]), "record": True if not r or r["record"] is None else bool(r["record"])}

def set_pref(user, auto=None, record=None):
    cur = get_prefs(user)
    auto = cur["auto"] if auto is None else bool(auto); record = cur["record"] if record is None else bool(record)
    with conn() as c:
        c.execute("""INSERT INTO prefs (user, auto, updated, record) VALUES (?,?,?,?)
                     ON CONFLICT(user) DO UPDATE SET auto=excluded.auto, record=excluded.record, updated=excluded.updated""",
                  (user, int(auto), time.time(), int(record)))
        if not auto: c.execute("DELETE FROM schedules WHERE user=? AND state='pending'", (user,))

def replace_schedule(user, rows, now):
    """rows: dicts url_key, meeting_url, title, start, end, invited(json). Upcoming pending rows not in the list are removed;
    rows already joined / skipped / missed keep their state (only title, end and invitees are refreshed)."""
    keys = {(r["url_key"], r["start"]) for r in rows}
    with conn() as c:
        for r in c.execute("SELECT url_key, start FROM schedules WHERE user=? AND state='pending' AND end > ?", (user, now)).fetchall():
            if (r["url_key"], r["start"]) not in keys: c.execute("DELETE FROM schedules WHERE user=? AND url_key=? AND start=?", (user, r["url_key"], r["start"]))
        for r in rows:
            c.execute("""INSERT INTO schedules (user, url_key, meeting_url, title, start, end, invited, state, updated) VALUES (?,?,?,?,?,?,?,'pending',?)
                         ON CONFLICT(user, url_key, start) DO UPDATE SET title=excluded.title, end=excluded.end, invited=excluded.invited,
                         meeting_url=excluded.meeting_url, updated=excluded.updated""",
                      (user, r["url_key"], r["meeting_url"], r["title"], r["start"], r["end"], r["invited"], now))

def schedule_for(user, now, horizon_s=36 * 3600):
    with conn() as c:
        return [dict(r) for r in c.execute("SELECT url_key, meeting_url, title, start, end, state, mid FROM schedules WHERE user=? AND end > ? AND start < ? ORDER BY start",
                                           (user, now, now + horizon_s))]

def schedule_get(user, url_key, start=None):
    with conn() as c:
        if start is None:
            r = c.execute("SELECT * FROM schedules WHERE user=? AND url_key=? ORDER BY ABS(start - ?) LIMIT 1", (user, url_key, time.time())).fetchone()
        else:
            r = c.execute("SELECT * FROM schedules WHERE user=? AND url_key=? AND start=?", (user, url_key, start)).fetchone()
    return dict(r) if r else None

def schedule_by_mid(mid, user):
    with conn() as c:
        r = c.execute("SELECT * FROM schedules WHERE mid=? AND user=? LIMIT 1", (mid, user)).fetchone()
    return dict(r) if r else None

def schedule_set(user, url_key, start, **kw):
    kw["updated"] = time.time()
    with conn() as c:
        c.execute(f"UPDATE schedules SET {', '.join(k + '=?' for k in kw)} WHERE user=? AND url_key=? AND start=?", (*kw.values(), user, url_key, start))

def schedule_due(now, early_s, late_s):
    with conn() as c:
        return [dict(r) for r in c.execute("""SELECT s.* FROM schedules s JOIN prefs p ON p.user = s.user AND p.auto = 1
                                               WHERE s.state='pending' AND s.start - ? <= ? AND ? <= s.start + ? AND s.end > ? ORDER BY s.start""",
                                           (early_s, now, now, late_s, now))]

def schedule_expire(now, late_s):
    with conn() as c:
        c.execute("UPDATE schedules SET state='missed', updated=? WHERE state='pending' AND (start + ? < ? OR end <= ?)", (now, late_s, now, now))

def recent_by_url(url_key, since):
    with conn() as c:
        r = c.execute("SELECT * FROM meetings WHERE url_key=? AND created >= ? ORDER BY created DESC LIMIT 1", (url_key, since)).fetchone()
    return dict(r) if r else None

# ---- backups ----
def backup_pending():
    with conn() as c:
        return [dict(r) for r in c.execute("""SELECT id, created FROM meetings WHERE state='done' AND recording=1
                                              AND id NOT IN (SELECT meeting_id FROM backups) ORDER BY created""")]

def backup_done(mid, blob, size):
    with conn() as c: c.execute("INSERT OR REPLACE INTO backups VALUES (?,?,?,?)", (mid, blob, size, time.time()))


# ---- automatic re-summarize ----
def summary_failed(min_age_s, max_tries):
    """Meetings whose minutes failed (transcript kept, no summary) and are due for another automatic try."""
    import time as _t
    with conn() as c:
        rows = c.execute("""SELECT m.id,
                 (SELECT COUNT(*) FROM events e WHERE e.meeting_id=m.id AND e.kind='auto_resummary'),
                 (SELECT MAX(ts) FROM events e WHERE e.meeting_id=m.id AND e.kind='auto_resummary')
               FROM meetings m WHERE COALESCE(m.transcript,'')<>'' AND COALESCE(m.summary,'')='' AND (
                 (m.state IN ('done','failed') AND COALESCE(m.error,'') LIKE 'Minutes could not be generated%')
                 OR (m.state='summarizing' AND COALESCE(m.updated,0) < ?))""", (_t.time() - 1800,)).fetchall()
    now = _t.time()
    return [r[0] for r in rows if r[1] < max_tries and (r[2] or 0) < now - min_age_s]
