"""M.O.M as an MCP server: people connect Claude (claude.ai custom connector, Claude Desktop, Claude Code) to
https://<public base>/mcp and ask about their own meetings.

Read-only tools: list_meetings, search_meetings, get_meeting_notes, get_transcript. Every tool sees exactly what the
M.O.M page shows that person: meetings they sent M.O.M to, or were added to as viewers (same rule as app.can_see).

Sign-in is OAuth 2.1, as remote MCP connectors expect:
- /.well-known/oauth-protected-resource and /.well-known/oauth-authorization-server (metadata),
- POST /oauth/register (dynamic client registration), GET /oauth/authorize (authorization code + PKCE S256),
  POST /oauth/token (code and refresh_token grants), POST /oauth/revoke.
The person signs in on /oauth/authorize with their Shiprocket Google account (Google Identity Services button; the ID
token is checked like the add-on's: verified email, @ALLOWED_DOMAIN, audience = MOM_GOOGLE_WEB_CLIENT_ID; pilot list
applies). Tokens are random, stored only as SHA-256 hashes; access tokens last 1 h, refresh tokens 30 days (rotated)."""
import base64, hashlib, html, json, os, secrets, time, urllib.parse
import datetime as dt
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from . import config as C, db, auth

router = APIRouter()
ACCESS_TTL, REFRESH_TTL, CODE_TTL = 3600, 30 * 86400, 300
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SCOPE = "meetings.read"

def web_client_id() -> str:
    v = os.environ.get("MOM_GOOGLE_WEB_CLIENT_ID", "").strip()
    if not v and os.path.exists(f"{C.HOME}/google_web_client_id"): v = open(f"{C.HOME}/google_web_client_id").read().strip()
    return v

def base() -> str: return C.PUBLIC_BASE.rstrip("/")
def h(s) -> str: return hashlib.sha256(s.encode()).hexdigest()

with db.conn() as _c:
    _c.executescript("""
    CREATE TABLE IF NOT EXISTS oauth_clients (client_id TEXT PRIMARY KEY, name TEXT, redirect_uris TEXT, created REAL);
    CREATE TABLE IF NOT EXISTS oauth_codes (code_hash TEXT PRIMARY KEY, client_id TEXT, user TEXT, redirect_uri TEXT,
        challenge TEXT, scope TEXT, exp REAL);
    CREATE TABLE IF NOT EXISTS oauth_tokens (token_hash TEXT PRIMARY KEY, kind TEXT, client_id TEXT, user TEXT, scope TEXT,
        exp REAL, created REAL);
    CREATE INDEX IF NOT EXISTS oauth_tokens_user ON oauth_tokens(user);""")

def _err(status, error, desc=""):
    return JSONResponse({"error": error, "error_description": desc}, status_code=status, headers={"Cache-Control": "no-store"})

# ---------------- metadata ----------------
@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource():
    return {"resource": base() + "/mcp", "authorization_servers": [base()], "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"], "resource_name": "M.O.M by Twenty2"}

@router.get("/.well-known/oauth-authorization-server")
async def authorization_server():
    b = base()
    return {"issuer": b, "authorization_endpoint": b + "/oauth/authorize", "token_endpoint": b + "/oauth/token",
            "registration_endpoint": b + "/oauth/register", "revocation_endpoint": b + "/oauth/revoke",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": [SCOPE]}

# ---------------- dynamic client registration ----------------
def _ok_redirect(u: str) -> bool:
    p = urllib.parse.urlparse(u)
    return p.scheme == "https" or (p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1"))

@router.post("/oauth/register")
async def register(request: Request):
    try: d = await request.json()
    except Exception: return _err(400, "invalid_client_metadata", "JSON body expected")
    uris = d.get("redirect_uris") or []
    if not uris or not all(isinstance(u, str) and _ok_redirect(u) for u in uris):
        return _err(400, "invalid_redirect_uri", "redirect_uris must be https (or http://localhost)")
    cid = "mom_" + secrets.token_urlsafe(18); name = str(d.get("client_name") or "MCP client")[:80]
    with db.conn() as c: c.execute("INSERT INTO oauth_clients VALUES (?,?,?,?)", (cid, name, json.dumps(uris), time.time()))
    return JSONResponse({"client_id": cid, "client_name": name, "redirect_uris": uris, "token_endpoint_auth_method": "none",
                         "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                         "client_id_issued_at": int(time.time())}, status_code=201)

def _client(cid):
    with db.conn() as c: r = c.execute("SELECT * FROM oauth_clients WHERE client_id=?", (cid,)).fetchone()
    return dict(r, redirect_uris=json.loads(r["redirect_uris"])) if r else None

# ---------------- authorize: Google sign-in + consent ----------------
PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect M.O.M</title><style>body{font:16px/1.5 system-ui,sans-serif;max-width:460px;margin:12vh auto;padding:0 20px;color:#1d2433}
h1{font-size:22px;margin:0 0 8px}.box{border:1px solid #dde1ea;border-radius:10px;padding:22px}.muted{color:#5b6475;font-size:14px}
#err{color:#b3261e;margin-top:12px}</style><script src="https://accounts.google.com/gsi/client" async></script></head><body>
<div class="box"><h1>Connect __CLIENT__ to M.O.M</h1>
<p>__CLIENT__ will be able to <b>read</b> the minutes and transcripts of your M.O.M meetings: the ones you sent M.O.M to,
or were added to. It cannot join, change or delete anything.</p>
<p class="muted">Sign in with your Shiprocket Google account to continue.</p>
<div id="g_id_onload" data-client_id="__GCID__" data-callback="onSignIn" data-hd="__DOMAIN__" data-auto_prompt="false"></div>
<div class="g_id_signin" data-type="standard" data-text="continue_with" data-shape="pill"></div><div id="err"></div></div>
<script>const REQ=__REQ__;
function onSignIn(r){fetch('/oauth/authorize/complete',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify(Object.assign({credential:r.credential},REQ))}).then(x=>x.json().then(j=>({ok:x.ok,j})))
 .then(({ok,j})=>{if(ok&&j.redirect){location.href=j.redirect}else{document.getElementById('err').textContent=j.error_description||j.detail||'Sign-in failed'}})}
</script></body></html>"""

def _check_authorize(q: dict):
    cl = _client(q.get("client_id", ""))
    if not cl: return None, "unknown client_id"
    if q.get("redirect_uri") not in cl["redirect_uris"]: return None, "redirect_uri is not registered for this client"
    if q.get("response_type") != "code": return None, "response_type must be code"
    if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"): return None, "PKCE S256 is required"
    return cl, None

@router.get("/oauth/authorize", response_class=HTMLResponse)
async def authorize(request: Request):
    q = dict(request.query_params); cl, why = _check_authorize(q)
    if why: return HTMLResponse(f"<p>Cannot connect: {html.escape(why)}</p>", status_code=400)
    if not web_client_id(): return HTMLResponse("<p>M.O.M sign-in for Claude is not configured yet (Google web client id missing).</p>", status_code=503)
    keep = {k: q.get(k, "") for k in ("client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method", "scope", "resource")}
    page = (PAGE.replace("__CLIENT__", html.escape(cl["name"])).replace("__GCID__", html.escape(web_client_id()))
            .replace("__DOMAIN__", html.escape(C.ALLOWED_DOMAIN)).replace("__REQ__", json.dumps(keep).replace("<", "\\u003c")))
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

async def _google_user(cred: str) -> str:
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": cred})
    if r.status_code != 200: raise ValueError("invalid Google sign-in")
    d = r.json(); email = (d.get("email") or "").lower()
    if d.get("aud") != web_client_id(): raise ValueError("sign-in was not made for M.O.M")
    if d.get("email_verified") not in (True, "true"): raise ValueError("email not verified")
    if not email.endswith("@" + C.ALLOWED_DOMAIN): raise ValueError(f"only @{C.ALLOWED_DOMAIN} accounts")
    auth.check_allowed(email)
    return email

@router.post("/oauth/authorize/complete")
async def authorize_complete(request: Request):
    d = await request.json(); cl, why = _check_authorize(dict(d, response_type="code"))
    if why: return _err(400, "invalid_request", why)
    try:
        if C.AUTH_DEV and auth.is_local(request) and request.headers.get("x-dev-user"): user = request.headers["x-dev-user"].lower()
        else: user = await _google_user(d.get("credential") or "")
    except Exception as e:
        return _err(403, "access_denied", getattr(e, "detail", None) or str(e))
    code = secrets.token_urlsafe(32)
    with db.conn() as c:
        c.execute("INSERT INTO oauth_codes VALUES (?,?,?,?,?,?,?)", (h(code), cl["client_id"], user, d["redirect_uri"],
                  d["code_challenge"], SCOPE, time.time() + CODE_TTL))
    sep = "&" if "?" in d["redirect_uri"] else "?"
    q = {"code": code, **({"state": d["state"]} if d.get("state") else {})}
    return {"redirect": d["redirect_uri"] + sep + urllib.parse.urlencode(q)}

# ---------------- token / revoke ----------------
def _issue(c, cid, user, scope):
    a, r, now = secrets.token_urlsafe(32), secrets.token_urlsafe(40), time.time()
    c.execute("INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?,?)", (h(a), "access", cid, user, scope, now + ACCESS_TTL, now))
    c.execute("INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?,?)", (h(r), "refresh", cid, user, scope, now + REFRESH_TTL, now))
    c.execute("DELETE FROM oauth_tokens WHERE exp < ?", (now,))
    return JSONResponse({"access_token": a, "token_type": "Bearer", "expires_in": ACCESS_TTL, "refresh_token": r, "scope": scope},
                        headers={"Cache-Control": "no-store"})

async def _form(request: Request) -> dict:
    """OAuth endpoints take application/x-www-form-urlencoded (JSON also accepted); parsed here, no python-multipart needed."""
    raw = (await request.body()).decode("utf-8", "replace")
    if "json" in request.headers.get("content-type", ""):
        try: return {k: str(v) for k, v in json.loads(raw or "{}").items()}
        except Exception: return {}
    return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

@router.post("/oauth/token")
async def token(request: Request):
    f = await _form(request); gt = f.get("grant_type")
    with db.conn() as c:
        if gt == "authorization_code":
            row = c.execute("SELECT * FROM oauth_codes WHERE code_hash=?", (h(f.get("code", "")),)).fetchone()
            if row: c.execute("DELETE FROM oauth_codes WHERE code_hash=?", (row["code_hash"],))       # single use
            if not row or row["exp"] < time.time(): return _err(400, "invalid_grant", "code expired or unknown")
            if f.get("client_id") and f["client_id"] != row["client_id"]: return _err(400, "invalid_grant", "client mismatch")
            if f.get("redirect_uri") and f["redirect_uri"] != row["redirect_uri"]: return _err(400, "invalid_grant", "redirect_uri mismatch")
            v = f.get("code_verifier", "")
            chal = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")
            if not v or not secrets.compare_digest(chal, row["challenge"]): return _err(400, "invalid_grant", "PKCE check failed")
            return _issue(c, row["client_id"], row["user"], row["scope"])
        if gt == "refresh_token":
            row = c.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind='refresh'", (h(f.get("refresh_token", "")),)).fetchone()
            if not row or row["exp"] < time.time(): return _err(400, "invalid_grant", "refresh token expired or unknown")
            if f.get("client_id") and f["client_id"] != row["client_id"]: return _err(400, "invalid_grant", "client mismatch")
            c.execute("DELETE FROM oauth_tokens WHERE token_hash=?", (row["token_hash"],))         # rotate
            auth.check_allowed(row["user"])
            return _issue(c, row["client_id"], row["user"], row["scope"])
    return _err(400, "unsupported_grant_type", "use authorization_code or refresh_token")

@router.post("/oauth/revoke")
async def revoke(request: Request):
    f = await _form(request)
    with db.conn() as c: c.execute("DELETE FROM oauth_tokens WHERE token_hash=?", (h(f.get("token", "")),))
    return Response(status_code=200)

def _bearer_user(request: Request):
    a = request.headers.get("authorization", "")
    if not a.lower().startswith("bearer "): return None
    with db.conn() as c:
        r = c.execute("SELECT user, exp FROM oauth_tokens WHERE token_hash=? AND kind='access'", (h(a[7:].strip()),)).fetchone()
    if not r or r["exp"] < time.time(): return None
    try: return auth.check_allowed(r["user"])
    except Exception: return None

# ---------------- MCP tools ----------------
def _can_see(m, user):
    return m.get("requested_by") == user or user in {e.lower() for e in (m.get("viewers") or "").split(",") if e}

def _when(t): return dt.datetime.fromtimestamp(t, IST).strftime("%d %b %Y %H:%M IST") if t else "-"
def _mins(m):
    s, e = m.get("started"), m.get("ended")
    return round((e - s) / 60) if s and e else None
def _card(m, people=True):
    out = {"meeting_id": m["id"], "title": m.get("title") or "(untitled meeting)", "date": _when(m.get("started") or m.get("created")),
           "duration_min": _mins(m), "status": m.get("state"), "has_minutes": bool((m.get("summary") or "").strip())}
    if people: out["participants"] = sorted(set(db.participants(m["id"]).values()))
    return out

def _mine(user, days=None, limit=500):
    rows = db.list_for(user, limit=limit)
    if days: rows = [m for m in rows if (m.get("created") or 0) >= time.time() - days * 86400]
    return rows

def _get(user, mid):
    m = db.get(str(mid or ""))
    if not m or not _can_see(m, user): raise LookupError("No meeting with that id among the meetings you can see.")
    return m

TOOLS = [
    {"name": "list_meetings", "title": "List my meetings",
     "description": "List the user's M.O.M meetings, newest first: id, title, date, duration, participants, and whether minutes exist.",
     "inputSchema": {"type": "object", "properties": {"days": {"type": "integer", "description": "Only meetings from the last N days (default 30)", "minimum": 1, "maximum": 365},
                                                       "limit": {"type": "integer", "description": "Maximum meetings to return (default 20)", "minimum": 1, "maximum": 100}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "search_meetings", "title": "Search my meetings",
     "description": "Find the user's meetings whose title, minutes or transcript contain the words, with a short matching snippet.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "description": "Words to look for (any language M.O.M transcribes)"},
                                                       "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["query"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "get_meeting_notes", "title": "Get meeting minutes",
     "description": "Minutes of one meeting (summary, decisions, action items) with title, date, duration and participants.",
     "inputSchema": {"type": "object", "properties": {"meeting_id": {"type": "string"}}, "required": ["meeting_id"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "get_transcript", "title": "Get meeting transcript",
     "description": "Full transcript of one meeting, with speakers where M.O.M knew them. Long transcripts are cut at max_chars.",
     "inputSchema": {"type": "object", "properties": {"meeting_id": {"type": "string"},
                                                       "max_chars": {"type": "integer", "minimum": 1000, "maximum": 200000, "description": "default 60000"}},
                     "required": ["meeting_id"]},
     "annotations": {"readOnlyHint": True}},
]

def _snippet(text, words, width=160):
    low = text.lower()
    for w in words:
        i = low.find(w)
        if i >= 0: return ("…" if i > width // 2 else "") + text[max(0, i - width // 2): i + width // 2].replace("\n", " ") + "…"
    return ""

def call_tool(user, name, a):
    if name == "list_meetings":
        rows = _mine(user, days=int(a.get("days") or 30))[: int(a.get("limit") or 20)]
        return {"meetings": [_card(m) for m in rows], "count": len(rows)}
    if name == "search_meetings":
        words = [w for w in str(a.get("query") or "").lower().split() if w]
        if not words: raise ValueError("query is empty")
        hits = []
        for m in _mine(user):
            hay = " ".join([m.get("title") or "", m.get("summary") or "", m.get("transcript") or ""]).lower()
            if all(w in hay for w in words):
                hits.append(dict(_card(m, people=False), snippet=_snippet(" ".join([m.get("summary") or "", m.get("transcript") or ""]), words)))
            if len(hits) >= int(a.get("limit") or 10): break
        return {"query": a.get("query"), "matches": hits, "count": len(hits)}
    if name == "get_meeting_notes":
        m = _get(user, a.get("meeting_id")); out = _card(m)
        s = (m.get("summary") or "").strip()
        out["minutes"] = s or ("Minutes are being written." if m.get("state") == "summarizing" else
                               (m.get("error") or "No minutes for this meeting (M.O.M may not have been admitted)."))
        return out
    if name == "get_transcript":
        m = _get(user, a.get("meeting_id")); t = m.get("transcript") or ""; n = int(a.get("max_chars") or 60000)
        return dict(_card(m, people=False), transcript=t[:n] or "No transcript for this meeting.", truncated=len(t) > n, total_chars=len(t))
    raise KeyError(f"unknown tool {name}")

# ---------------- MCP endpoint (streamable HTTP, JSON responses, stateless) ----------------
def _unauth():
    return JSONResponse({"error": "invalid_token", "error_description": "sign in to M.O.M"}, status_code=401,
                        headers={"WWW-Authenticate": f'Bearer resource_metadata="{base()}/.well-known/oauth-protected-resource", scope="{SCOPE}"'})

def _rpc(user, msg):
    mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None: return None                                            # notification
    def ok(r): return {"jsonrpc": "2.0", "id": mid, "result": r}
    if method == "initialize":
        v = p.get("protocolVersion"); v = v if v in PROTOCOLS else PROTOCOLS[0]
        return ok({"protocolVersion": v, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "M.O.M by Twenty2", "version": "1.0"},
                   "instructions": "Read the signed-in user's M.O.M meeting minutes and transcripts. Use list_meetings or "
                                   "search_meetings to find a meeting, then get_meeting_notes or get_transcript with its meeting_id."})
    if method == "ping": return ok({})
    if method == "tools/list": return ok({"tools": TOOLS})
    if method == "tools/call":
        try:
            r = call_tool(user, p.get("name"), p.get("arguments") or {})
            return ok({"content": [{"type": "text", "text": json.dumps(r, ensure_ascii=False, indent=1)}], "structuredContent": r, "isError": False})
        except KeyError as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": str(e)}}
        except Exception as e:
            return ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}

@router.post("/mcp")
async def mcp(request: Request):
    user = _bearer_user(request)
    if not user: return _unauth()
    try: body = await request.json()
    except Exception: return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
    if isinstance(body, list):
        out = [r for r in (_rpc(user, m) for m in body) if r]
        return JSONResponse(out) if out else Response(status_code=202)
    r = _rpc(user, body)
    return JSONResponse(r) if r else Response(status_code=202)

@router.get("/mcp")
async def mcp_get(request: Request):
    if not _bearer_user(request): return _unauth()
    return Response(status_code=405, headers={"Allow": "POST"})

# ---------------- "Use M.O.M in Claude" page (linked from the add-on and the minutes page) ----------------
CLAUDE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>M.O.M in Claude</title><style>body{font:16px/1.6 system-ui,sans-serif;max-width:680px;margin:6vh auto;padding:0 20px;color:#1d2433}
h1{font-size:26px;margin:0 0 6px}h2{font-size:18px;margin:28px 0 6px}code,.url{font-family:ui-monospace,Menlo,monospace;font-size:14px}
.url{display:flex;gap:8px;align-items:center;border:1px solid #dde1ea;border-radius:8px;padding:10px 12px;background:#f7f8fb;word-break:break-all}
button{font:inherit;font-size:14px;padding:6px 12px;border:1px solid #c9cfdb;border-radius:6px;background:#fff;cursor:pointer}
ol{padding-left:20px}.muted{color:#5b6475;font-size:14px}pre{background:#f7f8fb;border:1px solid #dde1ea;border-radius:8px;padding:10px 12px;overflow-x:auto}</style></head>
<body><h1>Use M.O.M in Claude</h1>
<p>Connect Claude to M.O.M and ask about your meetings: "what did we decide in Monday's review?", "list my action items from this week",
"find the meeting where we discussed the RTO pilot".</p>
<div class="url"><span id="u">__MCP__</span><button onclick="navigator.clipboard.writeText(document.getElementById('u').textContent);this.textContent='Copied'">Copy</button></div>
<h2>Claude on the web or the desktop app</h2>
<ol><li>Open <b>Settings → Connectors</b> and choose <b>Add custom connector</b>.</li>
<li>Name it <b>M.O.M</b> and paste the address above.</li>
<li>Click <b>Connect</b> and sign in with your Shiprocket Google account.</li></ol>
<h2>Claude Code</h2><pre>claude mcp add --transport http mom __MCP__</pre>
<p class="muted">Then run <code>/mcp</code> in Claude Code and sign in.</p>
<h2>What Claude can see</h2>
<p>Only your meetings: the ones you sent M.O.M to, or were added to. Claude can read their minutes and transcripts; it cannot
join meetings or change anything. Sign-in lasts 30 days; remove the connector in Claude to disconnect.</p>
</body></html>"""

@router.get("/claude", response_class=HTMLResponse)
async def claude_page():
    return HTMLResponse(CLAUDE_PAGE.replace("__MCP__", html.escape(base() + "/mcp")))
