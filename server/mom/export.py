"""Plain files next to the recording, so a meeting folder on the data drive is complete on its own:
transcript.txt (speaker lines), segments.json (timed lines), minutes.md (when the minutes exist). Best effort, never raises."""
import json, logging, os
from . import config as C, db

log = logging.getLogger("mom.export")

def _write(p, text):
    tmp = p + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f: f.write(text)
    os.replace(tmp, p)

def write(mid):
    try:
        m = db.get(mid)
        if not m or not m.get("record", 1): return          # recording off: nothing on disk (text stays in the database only)
        d = f"{C.AUDIO_DIR}/{mid}"; os.makedirs(d, mode=0o700, exist_ok=True)
        if m.get("transcript"): _write(f"{d}/transcript.txt", m["transcript"] + "\n")
        segs = db.segments(mid)
        if segs: _write(f"{d}/segments.json", json.dumps([dict(t0=s["t0"], t1=s["t1"], speaker=s["speaker"], text=s["text"]) for s in segs], ensure_ascii=False))
        if m.get("summary"): _write(f"{d}/minutes.md", m["summary"] + "\n")
    except Exception as e:
        log.warning("export %s: %s", mid, type(e).__name__)
