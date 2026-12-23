"""Encrypted off-machine copies of finished meetings.

Bundle  = tar of the meeting folder's compressed files (recording.webm, tracks/*.opus, peaks.json) + meeting.json (title, transcript,
          minutes, segments). Encrypted with AES-256-GCM in 4 MB chunks (each chunk: own random nonce, index bound as associated data).
          File name = HMAC(key, meeting id)[:20], so names reveal nothing.
Nightly (02:30 IST): new bundles -> Our_GPU (rdp@10.0.0.3:BACKUP_DIR/<yyyy-mm>/), size verified over ssh; remote copies older than
          RETENTION_DAYS are deleted.
Weekly (Sunday 03:30 IST): the week's bundles -> a private, gated Hugging Face dataset with a neutral name and README; folders older
          than RETENTION_DAYS are deleted there too (history squashed). Only runs when the user has put a token in secrets/hf_token.
The key lives in secrets/archive_key (and a copy on Our_GPU outside the backup folder); it never goes to Hugging Face."""
import base64, datetime as dt, hashlib, hmac, io, json, logging, os, secrets as pysecrets, shutil, struct, subprocess, tarfile, time
from . import config as C, db

log = logging.getLogger("mom.backup")
REMOTE = os.environ.get("MOM_BACKUP_REMOTE", "rdp@10.0.0.3")
REMOTE_DIR = os.environ.get("MOM_BACKUP_DIR", "/media/rdp/nvme0n1/mom_backup")
REMOTE_KEY_PATH = os.environ.get("MOM_BACKUP_KEYCOPY", "/home/rdp/.config/mom/archive_key")
OUTBOX = f"{C.DATA}/outbox"                      # encrypted bundles waiting for the weekly Hugging Face push
MAGIC, CHUNK = b"MOMA1\n", 4 * 1024 * 1024
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
STATE_FILE = f"{C.DATA}/backup_state.json"
STATE = {"last_backup": None, "last_hf": None, "last_error": None}
try: STATE.update(json.load(open(STATE_FILE)))
except Exception: pass

def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f: json.dump(STATE, f)
    os.replace(tmp, STATE_FILE)

# ---------------- crypto ----------------
def key() -> bytes:
    p = f"{C.HOME}/secrets/archive_key"
    if not os.path.exists(p):
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f: f.write(base64.b64encode(pysecrets.token_bytes(32)).decode())
    return base64.b64decode(open(p).read().strip())

def blob_name(mid) -> str:
    return hmac.new(key(), f"bundle:{mid}".encode(), hashlib.sha256).hexdigest()[:20]

def encrypt_stream(src, dst):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    g = AESGCM(key()); dst.write(MAGIC); i = 0
    while True:
        chunk = src.read(CHUNK)
        if not chunk: break
        nonce = pysecrets.token_bytes(12); ct = g.encrypt(nonce, chunk, struct.pack(">Q", i))
        dst.write(struct.pack(">I", len(ct)) + nonce + ct); i += 1
    nonce = pysecrets.token_bytes(12); end = g.encrypt(nonce, b"", struct.pack(">Q", i) + b"END")   # authenticated end: cuts are detected
    dst.write(struct.pack(">I", len(end)) + nonce + end)

def decrypt_stream(src, dst, k=None):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    g = AESGCM(k or key())
    if src.read(len(MAGIC)) != MAGIC: raise ValueError("not an archive file")
    i = 0
    while True:
        head = src.read(4)
        if len(head) < 4: raise ValueError("archive is truncated")
        n = struct.unpack(">I", head)[0]; nonce = src.read(12); ct = src.read(n)
        if n == 16:                                       # an empty chunk is only ever the authenticated end marker
            g.decrypt(nonce, ct, struct.pack(">Q", i) + b"END"); return
        dst.write(g.decrypt(nonce, ct, struct.pack(">Q", i))); i += 1

# ---------------- bundle ----------------
def make_bundle(mid) -> str:
    """encrypted bundle of one finished meeting -> path in OUTBOX"""
    m = db.get(mid); d = f"{C.AUDIO_DIR}/{mid}"
    meta = {k: m.get(k) for k in ("id", "title", "meeting_url", "created", "started", "ended", "requested_by", "lang", "transcript", "summary")}
    meta["participants"] = db.participants(mid); meta["segments"] = db.segments(mid)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as t:
        b = json.dumps(meta, ensure_ascii=False).encode(); ti = tarfile.TarInfo("meeting.json"); ti.size = len(b); ti.mtime = time.time()
        t.addfile(ti, io.BytesIO(b))
        tracks = [f"tracks/{f}" for f in sorted(os.listdir(f"{d}/tracks"))] if os.path.isdir(f"{d}/tracks") else []
        for rel in ["recording.webm", "peaks.json"] + tracks:
            if os.path.exists(f"{d}/{rel}"): t.add(f"{d}/{rel}", arcname=rel)
    raw.seek(0); os.makedirs(OUTBOX, mode=0o700, exist_ok=True)
    out = f"{OUTBOX}/{blob_name(mid)}.bin"; tmp = out + ".tmp"
    with open(tmp, "wb") as f: encrypt_stream(raw, f)
    os.replace(tmp, out); return out

# ---------------- nightly copy to Our_GPU ----------------
def _ssh(cmd, timeout=120):
    return subprocess.run(SSH + [REMOTE, cmd], capture_output=True, text=True, timeout=timeout)

def nightly():
    """bundle every finished meeting not yet backed up, copy it to Our_GPU, verify, record it; prune remote copies > retention"""
    done = 0
    if _ssh(f"test -f {REMOTE_KEY_PATH}").returncode != 0:          # keep a copy of the key on Our_GPU, outside the backup folder
        kp = f"{C.HOME}/secrets/archive_key"; key()
        subprocess.run(SSH + [REMOTE, f"mkdir -p $(dirname {REMOTE_KEY_PATH}) && chmod 700 $(dirname {REMOTE_KEY_PATH}) && umask 077 && cat > {REMOTE_KEY_PATH}"],
                       input=open(kp).read(), text=True, check=True, timeout=60)
    for m in db.backup_pending():
        mid = m["id"]
        try:
            path = make_bundle(mid); size = os.path.getsize(path)
            month = dt.datetime.fromtimestamp(m["created"], IST).strftime("%Y-%m")
            rdir = f"{REMOTE_DIR}/{month}"; name = os.path.basename(path)
            _ssh(f"mkdir -p {rdir} && chmod 700 {REMOTE_DIR} {rdir}").check_returncode()
            subprocess.run(["scp", "-q", "-o", "BatchMode=yes", path, f"{REMOTE}:{rdir}/{name}.part"], check=True, timeout=3600)
            got = _ssh(f"stat -c %s {rdir}/{name}.part && mv {rdir}/{name}.part {rdir}/{name}").stdout.split()
            if not got or int(got[0]) != size: raise RuntimeError(f"size mismatch {got} vs {size}")
            db.backup_done(mid, name, size); done += 1
        except Exception as e:
            STATE["last_error"] = f"{mid}: {type(e).__name__}: {str(e)[:200]}"; log.warning("backup %s failed: %s", mid, e)
    _ssh(f"find {REMOTE_DIR} -name '*.bin' -mtime +{int(C.RETENTION_DAYS)} -delete; find {REMOTE_DIR} -mindepth 1 -type d -empty -delete", timeout=600)
    STATE["last_backup"] = time.time(); save_state(); return done

# ---------------- weekly push to Hugging Face ----------------
def hf_token():
    p = f"{C.HOME}/secrets/hf_token"
    return open(p).read().strip() if os.path.exists(p) else None

def hf_weekly():
    tok = hf_token()
    if not tok: return "no token"
    from huggingface_hub import HfApi
    api = HfApi(token=tok)
    rp = f"{C.HOME}/secrets/hf_repo"
    if os.path.exists(rp):
        repo = open(rp).read().strip()
    else:
        repo = f"{api.whoami()['name']}/archive-{pysecrets.token_hex(3)}"
        api.create_repo(repo, repo_type="dataset", private=True, exist_ok=True)
        try: api.update_repo_settings(repo, repo_type="dataset", gated="manual")
        except Exception as e: log.warning("hf gating: %s", e)
        api.upload_file(path_or_fileobj=b"# Archive\n\nEncrypted data. Access is granted on request.\n", path_in_repo="README.md", repo_id=repo, repo_type="dataset")
        with open(os.open(rp, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f: f.write(repo)
    info = api.repo_info(repo, repo_type="dataset")
    if not getattr(info, "private", False): raise RuntimeError("refusing to upload: repository is not private")
    files = sorted(f for f in os.listdir(OUTBOX) if f.endswith(".bin")) if os.path.isdir(OUTBOX) else []
    if files:
        week = dt.datetime.now(IST).strftime("%G-w%V")
        api.upload_folder(folder_path=OUTBOX, path_in_repo=f"data/{week}", repo_id=repo, repo_type="dataset", allow_patterns=["*.bin"],
                          commit_message=f"update {week}")
        for f in files: os.remove(f"{OUTBOX}/{f}")
    cutoff = dt.datetime.now(IST) - dt.timedelta(days=C.RETENTION_DAYS)
    old = {p.split("/")[1] for p in api.list_repo_files(repo, repo_type="dataset") if p.startswith("data/") and p.count("/") >= 2
           and dt.datetime.strptime(p.split("/")[1] + "-1", "%G-w%V-%u").replace(tzinfo=IST) < cutoff}
    for w in sorted(old): api.delete_folder(f"data/{w}", repo_id=repo, repo_type="dataset", commit_message="retention")
    if old: api.super_squash_history(repo_id=repo, repo_type="dataset")      # drop the deleted files from history too
    STATE["last_hf"] = time.time(); save_state(); return f"pushed {len(files)}, pruned {len(old)} weeks"

# ---------------- schedule ----------------
def due(last, hour, minute, weekday=None):
    now = dt.datetime.now(IST)
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if weekday is not None: slot -= dt.timedelta(days=(slot.weekday() - weekday) % 7)
    if slot > now: slot -= dt.timedelta(days=7 if weekday is not None else 1)
    return last is None or last < slot.timestamp()

def health():
    return {"last_backup": STATE["last_backup"], "last_hf": STATE["last_hf"], "last_error": STATE["last_error"], "hf_enabled": bool(hf_token()),
            "pending": len(db.backup_pending())}
