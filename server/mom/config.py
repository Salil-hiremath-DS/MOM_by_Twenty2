"""M.O.M by Twenty2 (POC) — configuration. Every knob is an environment variable; secrets are read from files, never logged."""
import os, secrets as _secrets

HOME = os.environ.get("MOM_HOME", "/mom")
DATA = os.environ.get("MOM_DATA", f"{HOME}/data")                     # sqlite db + per-meeting audio
DB_PATH = f"{DATA}/mom.sqlite3"
AUDIO_DIR = f"{DATA}/audio"

# ASR = the deployed V9.1 endpoint. Base URLs are separate so tests can point at a local fake.
ASR_HTTP = os.environ.get("MOM_ASR_HTTP", "https://http.wdoc2rrk4s.ss-in.s9t.tech").rstrip("/")
ASR_WS = (os.environ.get("MOM_ASR_WS") or "ws" + ASR_HTTP.removeprefix("http")).rstrip("/")      # empty = same host as MOM_ASR_HTTP
ASR_KEY_FILE = os.environ.get("MOM_ASR_KEY_FILE", f"{HOME}/secrets/asr_key")
ASR_REST_MAX_S = float(os.environ.get("MOM_ASR_REST_MAX_S", "4500"))   # /transcribe body limit is 50 MB: MP3 ~36 MB/h -> up to 75 min per request
ASR_WAV_MAX_S = float(os.environ.get("MOM_ASR_WAV_MAX_S", "900"))     # fallback if MP3 is refused: WAV, 15 min (29 MB) per request
FINAL_RETRY_S = float(os.environ.get("MOM_FINAL_RETRY_S", "1800"))    # keep retrying the final pass while the endpoint is down

ATTENDEE = os.environ.get("MOM_ATTENDEE", "http://localhost:8980")
CALLBACK_BASE = os.environ.get("MOM_CALLBACK", "ws://127.0.0.1:8970")
BOT_NAME = os.environ.get("MOM_BOT_NAME", "M.O.M by Twenty2")

LLM_PATH = os.environ.get("MOM_LLM", f"{HOME}/qwen3-4b-instruct-2507")
LLM_DEVICE = os.environ.get("MOM_LLM_DEVICE", "cuda:1")
LLM_SINGLE_PASS_TOKENS = int(os.environ.get("MOM_LLM_SINGLE_PASS_TOKENS", "120000"))

VIDEO_ENABLED = os.environ.get("MOM_VIDEO", "0") == "1"                # record cameras + shared screen (Attendee MP4), compressed after the meeting
VIDEO_RAW_DIR = os.environ.get("MOM_VIDEO_RAW_DIR", "/recordings/done")   # where Attendee drops finished raw recordings
MAX_ACTIVE = int(os.environ.get("MOM_MAX_ACTIVE", "50"))                # meetings recording at once
MIN_FREE_GB = float(os.environ.get("MOM_MIN_FREE_GB", "10"))            # refuse new meetings below this much free disk
BACKUP_ENABLED = os.environ.get("MOM_BACKUP", "0") == "1"             # nightly Our_GPU copy + weekly HF push (production only)
JOIN_TIMEOUT_S = float(os.environ.get("MOM_JOIN_TIMEOUT_S", "300"))     # not in the meeting after this -> join_failed
IDLE_END_S = float(os.environ.get("MOM_IDLE_END_S", "900"))             # no audio for this long -> end the meeting
MAX_MEETING_S = float(os.environ.get("MOM_MAX_MEETING_S", str(4 * 3600)))
POLL_S = float(os.environ.get("MOM_POLL_S", "5"))
AUTO_EARLY_S = float(os.environ.get("MOM_AUTO_EARLY_S", "60"))          # auto-join: send the bot this long before the start time
AUTO_LATE_S = float(os.environ.get("MOM_AUTO_LATE_S", "600"))           # ... or up to this long after it (late sync / busy)
AUTO_JOIN_WAIT_S = float(os.environ.get("MOM_AUTO_JOIN_WAIT_S", "900")) # auto-join: wait this long to be admitted (people come late)
AUTO_RETRIES = int(os.environ.get("MOM_AUTO_RETRIES", "2"))             # auto-join: knock again this many times when nobody answered
NO_ANSWER_S = float(os.environ.get("MOM_NO_ANSWER_S", "300"))           # a join request refused after this long = nobody was there to answer
RETRY_MIN_LEFT_S = float(os.environ.get("MOM_RETRY_MIN_LEFT_S", "300")) # ... retried only while this much of the calendar slot is left
INVITED_GRACE_S = float(os.environ.get("MOM_INVITED_GRACE_S", "60"))    # no invited person left for this long -> leave and write minutes
ALONE_LEAVE_S = int(os.environ.get("MOM_ALONE_LEAVE_S", "60"))          # Attendee: bot alone in the meeting this long -> leave

ALLOWED_DOMAIN = os.environ.get("MOM_ALLOWED_DOMAIN", "shiprocket.com")
GOOGLE_AUDIENCES = [a for a in os.environ.get("MOM_GOOGLE_AUDIENCES", "").split(",") if a]   # OAuth client id(s) of the add-on
AUTH_DEV = os.environ.get("MOM_AUTH_DEV", "0") == "1"                   # tests / localhost only: X-Dev-User header
LINK_TTL_S = int(os.environ.get("MOM_LINK_TTL_S", str(14 * 24 * 3600)))
PUBLIC_BASE = os.environ.get("MOM_PUBLIC_BASE", "http://localhost:18970")   # used in "Open minutes" links
RETENTION_DAYS = float(os.environ.get("MOM_RETENTION_DAYS", "90"))           # audio, transcript and minutes are deleted after this
SUPPORT_EMAIL = os.environ.get("MOM_SUPPORT_EMAIL", "")
ALLOWED_USERS_FILE = os.environ.get("MOM_ALLOWED_USERS_FILE", f"{HOME}/allowed_users")   # pilot list: one email per line; no file = whole domain
MAX_USERS = int(os.environ.get("MOM_MAX_USERS", "10"))                                  # only the first MAX_USERS emails in the file count

def secret(name: str, make: bool = False) -> str:
    p = f"{HOME}/secrets/{name}"
    if make and not os.path.exists(p):
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        with open(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f: f.write(_secrets.token_urlsafe(32))
    return open(p).read().strip() if os.path.exists(p) else ""

def asr_headers() -> dict:
    """SIMPLISMART_AUTH_TOKEN from the environment, else the key file"""
    k = os.environ.get("SIMPLISMART_AUTH_TOKEN", "").strip() or (open(ASR_KEY_FILE).read().strip() if os.path.isfile(ASR_KEY_FILE) else "")
    return {"Authorization": "Bearer " + k} if k else {}
