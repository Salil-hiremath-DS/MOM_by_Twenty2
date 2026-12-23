"""Who is calling.
- Add-on / API: `Authorization: Bearer <Google ID token>` from ScriptApp.getIdentityToken() (or an OAuth access token from
  ScriptApp.getOAuthToken() in background triggers); verified with Google's tokeninfo endpoint
  (signature, expiry), then: email_verified, email in ALLOWED_DOMAIN, aud in GOOGLE_AUDIENCES (the add-on's OAuth client id).
- Minutes page: an HMAC-signed link (meeting id + viewer email + expiry), handed out by the API to an authenticated user.
- Pilot: if MOM_ALLOWED_USERS_FILE exists, only the first MAX_USERS emails in it may use M.O.M (others get 403).
- Dev/test: X-Dev-User header, only when MOM_AUTH_DEV=1 and the request comes from localhost.
- Localhost admin page (via SSH tunnel): no Cf-Connecting-Ip and client 127.0.0.1 -> admin."""
import base64, hashlib, hmac, time
import httpx
from fastapi import HTTPException, Request
from . import config as C

_cache: dict = {}
LINK_KEY = C.secret("link_key", make=True).encode()

async def _verify_google(token: str) -> str:
    hit = _cache.get(token)
    if hit and hit[1] > time.time(): return hit[0]
    is_jwt = token.count(".") == 2                              # ID token (panel) or OAuth access token (background calendar trigger)
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token" if is_jwt else "access_token": token})
    except httpx.HTTPError:
        raise HTTPException(503, "Google sign-in could not be checked, try again")
    if r.status_code >= 500: raise HTTPException(503, "Google sign-in could not be checked, try again")
    if r.status_code != 200: raise HTTPException(401, "invalid Google sign-in")
    d = r.json(); email = (d.get("email") or "").lower()
    if not is_jwt:                                              # access token: tokeninfo gives expires_in, and azp/aud = the app's client id
        d.setdefault("exp", time.time() + float(d.get("expires_in") or 300)); d["aud"] = d.get("azp") or d.get("aud")
    if d.get("email_verified") not in (True, "true"): raise HTTPException(401, "email not verified")
    if not email.endswith("@" + C.ALLOWED_DOMAIN): raise HTTPException(403, f"only @{C.ALLOWED_DOMAIN} accounts")
    if C.GOOGLE_AUDIENCES and d.get("aud") not in C.GOOGLE_AUDIENCES: raise HTTPException(401, "token is not for this app")
    now = time.time()
    if len(_cache) > 500:                                       # drop expired sign-ins so the cache stays small
        for k in [k for k, v in _cache.items() if v[1] <= now]: _cache.pop(k, None)
    _cache[token] = (email, min(float(d.get("exp", time.time() + 300)), time.time() + 600))
    return email

def allowed_users():
    """the pilot list, re-read on every check (edit the file, no restart); None = no list = every verified @domain account"""
    import os
    if not os.path.exists(C.ALLOWED_USERS_FILE): return None
    out = []
    for line in open(C.ALLOWED_USERS_FILE):
        e = line.split("#")[0].strip().lower()
        if e and "@" in e and e not in out: out.append(e)
    return out[: C.MAX_USERS]

def check_allowed(email: str) -> str:
    lst = allowed_users()
    if lst is not None and email not in lst:
        raise HTTPException(403, "M.O.M is in a pilot with a limited group. Ask the Shiprocket AI team for access.")
    return email

PROXY_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host", "x-forwarded-proto")

def is_local(req: Request) -> bool:
    """a direct connection from this machine; anything that came through a proxy (nginx, Caddy, Cloudflare, a load balancer) is outside"""
    return req.client is not None and req.client.host in ("127.0.0.1", "::1") and not any(req.headers.get(h) for h in PROXY_HEADERS)

async def user(req: Request) -> str:
    h = req.headers.get("authorization", "")
    if h.lower().startswith("bearer "):
        return check_allowed(await _verify_google(h[7:].strip()))
    if C.AUTH_DEV and is_local(req) and req.headers.get("x-dev-user"):
        return req.headers["x-dev-user"].lower()
    if is_local(req):
        return "admin@localhost"
    raise HTTPException(401, "sign in with your Shiprocket Google account")

def sign_link(mid: str, email: str) -> str:
    exp = int(time.time()) + C.LINK_TTL_S
    msg = f"{mid}|{email}|{exp}".encode()
    sig = base64.urlsafe_b64encode(hmac.new(LINK_KEY, msg, hashlib.sha256).digest()[:18]).decode().rstrip("=")
    return f"{C.PUBLIC_BASE}/m/{mid}?u={base64.urlsafe_b64encode(email.encode()).decode().rstrip('=')}&e={exp}&s={sig}"

def check_link(mid: str, u: str, e: str, s: str) -> str:
    try:
        email = base64.urlsafe_b64decode(u + "=" * (-len(u) % 4)).decode(); exp = int(e)
    except Exception:
        raise HTTPException(403, "bad link")
    good = base64.urlsafe_b64encode(hmac.new(LINK_KEY, f"{mid}|{email}|{exp}".encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
    if not hmac.compare_digest(good, s or "") or exp < time.time(): raise HTTPException(403, "link expired or invalid")
    return email
