"""Container health: M.O.M's own /health decides healthy/unhealthy; the ASR and LLM endpoints are reported, not judged."""
import json, os, sys, urllib.request, urllib.error
def get(url, headers=None, t=8):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=t) as r: return r.status, r.read(4000)
    except urllib.error.HTTPError as e: return e.code, b""
    except Exception as e: return 0, str(e).encode()[:200]
def keyfile(env, default=""):
    p = os.environ.get(env, default)
    try: return open(p).read().strip() if p else ""
    except Exception: return ""
port = os.environ.get("MOM_PORT", "8970")
code, body = get(f"http://127.0.0.1:{port}/health")
ok = code == 200 and json.loads(body or b"{}").get("ok") is True
ak = os.environ.get("SIMPLISMART_AUTH_TOKEN", "").strip() or keyfile("MOM_ASR_KEY_FILE")
asr, _ = get(os.environ.get("MOM_ASR_HTTP", "").rstrip("/") + "/health", {"Authorization": "Bearer " + ak} if ak else {})
lk = os.environ.get("MOM_LLM_API_KEY", "") or keyfile("MOM_LLM_API_KEY_FILE")
llm, lb = get(os.environ.get("MOM_LLM_URL", "").rstrip("/") + "/models", {"Authorization": "Bearer " + lk} if lk else {}, t=5)
try: models = [m["id"] for m in json.loads(lb)["data"]] if llm == 200 else []
except Exception: models = []
print(f"mom={'ok' if ok else f'FAIL http {code}'} asr_endpoint={asr} llm_endpoint={llm} llm_models={models}")
sys.exit(0 if ok else 1)
