"""Open an encrypted M.O.M archive bundle.
Usage: python tools/restore.py <bundle.bin> <output_folder> [--key /path/to/archive_key]
The key is $MOM_HOME/secrets/archive_key (a copy is on the backup machine). Output: meeting.json,
recording.webm, peaks.json, tracks/*.opus."""
import argparse, base64, io, os, sys, tarfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("bundle"); ap.add_argument("out"); ap.add_argument("--key", default=os.path.join(os.environ.get("MOM_HOME", "/mom"), "secrets/archive_key"))
    a = ap.parse_args()
    from mom.backup import decrypt_stream
    k = base64.b64decode(open(a.key).read().strip())
    buf = io.BytesIO()
    with open(a.bundle, "rb") as f: decrypt_stream(f, buf, k)
    buf.seek(0); os.makedirs(a.out, exist_ok=True)
    with tarfile.open(fileobj=buf) as t:
        for m in t.getmembers():
            if m.name.startswith("/") or ".." in m.name.split("/"): raise SystemExit(f"unsafe path in bundle: {m.name}")
        t.extractall(a.out)
    print("restored to", a.out, sorted(os.listdir(a.out)))

if __name__ == "__main__":
    main()
