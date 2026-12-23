"""Daily safe copy of the M.O.M database (SQLite online backup, works while the server runs).
Usage: python tools/db_backup.py [--loop]   env: MOM_DATA, MOM_DB_BACKUP_DIR (default $MOM_HOME/backups), MOM_DB_BACKUP_KEEP (14)"""
import os, sqlite3, sys, time
HOME = os.environ.get("MOM_HOME", "/mom"); DATA = os.environ.get("MOM_DATA", f"{HOME}/data")
OUT = os.environ.get("MOM_DB_BACKUP_DIR", f"{HOME}/backups"); KEEP = int(os.environ.get("MOM_DB_BACKUP_KEEP", "14"))

def once():
    os.umask(0o077); os.makedirs(OUT, exist_ok=True)
    out = f"{OUT}/mom-{time.strftime('%Y%m%d-%H%M%S')}.sqlite3"; tmp = out + ".tmp"
    src = sqlite3.connect(f"file:{DATA}/mom.sqlite3?mode=ro", uri=True); dst = sqlite3.connect(tmp)
    try:
        src.backup(dst); ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close(); src.close()
    if ok != "ok": os.remove(tmp); raise RuntimeError("copy failed the integrity check")
    os.replace(tmp, out)
    for f in sorted(f for f in os.listdir(OUT) if f.startswith("mom-") and f.endswith(".sqlite3"))[:-KEEP]: os.remove(f"{OUT}/{f}")
    print("database copied to", out, flush=True)

if __name__ == "__main__":
    while True:
        try: once(); wait = 86400
        except Exception as e:
            print("database backup failed:", e, flush=True); wait = 600
            if "--loop" not in sys.argv: sys.exit(1)
        if "--loop" not in sys.argv: break
        time.sleep(wait)
