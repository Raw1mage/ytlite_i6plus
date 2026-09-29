from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, Depends
from starlette.background import BackgroundTask
from fastapi.responses import HTMLResponse, RedirectResponse, Response, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
import httpx
import os
import json
import datetime
import hashlib
import threading
from googleapiclient.errors import HttpError
import google_auth_oauthlib.flow
from google.oauth2.credentials import Credentials
import google.auth.exceptions
from google.auth.transport.requests import Request as GoogleRequest
from urllib.parse import urlencode
from urllib.parse import urlparse, parse_qs

import uuid
import re

from queue_manager import QueueManager


class SubscriptionsUnavailable(Exception):
    """Raised when the Google API subscriptions call FAILED.

    Deliberately distinct from an empty list: 'the call failed' and
    'this user has no subscriptions' must never share one output.

    auth_expired is True when the cause is a Google OAuth RefreshError
    (e.g. invalid_grant): the user must sign in again; upstream is fine.
    """
    def __init__(self, error_type, auth_expired=False):
        super().__init__(error_type)
        self.auth_expired = auth_expired

    def user_message(self):
        if self.auth_expired:
            return f"Google 登入授權已過期或被撤銷（{self}），請重新登入。"
        return f"訂閱清單暫時無法取得（{self}）"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start the download worker once the event loop is actually running.

    The worker used to be created inside QueueManager.__init__, which runs at
    module import time -- i.e. wherever the ASGI server happens to import this
    file. uvicorn <0.47 imported it from inside the event loop, so it worked;
    0.47 moved config.load_app() out of the loop and every start died with
    `RuntimeError: no running event loop` (BR_20260821). Lifespan startup is
    the point where a running loop is guaranteed by contract rather than by
    an implementation detail of one server version.

    `queue_manager` is resolved here at call time, not at import time: it is
    constructed further down this module, long after this function is defined.

    The reason is printed rather than dropped -- if this ever logs anything
    but STARTED, two workers are draining one queue and that would otherwise
    be invisible.
    """
    task, reason = queue_manager.start_worker()
    print(f"[Startup] queue worker: {reason}", flush=True)
    yield


ROOT_PATH = os.getenv("ROOT_PATH", "/ytlite").rstrip("/")
app = FastAPI(lifespan=lifespan, root_path=ROOT_PATH)

from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

# Trust X-Forwarded-* headers from Nginx
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*") # or specific IP

# Support subpath routing if reverse proxy preserves prefix
if ROOT_PATH:
    @app.middleware("http")
    async def root_path_middleware(request: Request, call_next):
        path = request.scope.get("path", "")
        if path == ROOT_PATH or path.startswith(f"{ROOT_PATH}/"):
            trimmed = path[len(ROOT_PATH):]
            request.scope["path"] = trimmed if trimmed else "/"
            request.scope["root_path"] = ROOT_PATH
        return await call_next(request)

# Security: Session Key should be random in production
app.add_middleware(SessionMiddleware, secret_key="YOUR_SECRET_KEY_HERE")

def redirect_to(url: str, status_code: int = 307) -> RedirectResponse:
    if ROOT_PATH and url.startswith("/") and not url.startswith(f"{ROOT_PATH}/") and url != ROOT_PATH:
        target = f"{ROOT_PATH}{url}"
    else:
        target = url
    return RedirectResponse(url=target, status_code=status_code)

# Config
INVIDIOUS_API_URL = os.getenv("INVIDIOUS_API_URL", "http://invidious:3000")
# Base URL for OAuth Redirect (Optional Override)
CLIENT_BASE_URL = os.getenv("CLIENT_BASE_URL", "https://cms.thesmart.cc/ytlite").rstrip("/")

# Data Volume mapped to /app/data in Docker
DATA_DIR = "/app/data"
CLIENT_SECRETS_FILE = os.path.join(DATA_DIR, 'client_secret.json')
# We can also look in root if not found in data
if not os.path.exists(CLIENT_SECRETS_FILE):
     CLIENT_SECRETS_FILE = "client_secret.json"

# TOKEN_PATH = os.path.join(DATA_DIR, 'token.json') # Removed for security: use session storage
SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]

# Shared Platform GAuth (cms.thesmart.cc OpenCode platform SSO)
GAUTH_PATH = os.getenv("GAUTH_PATH", "/app/config/opencode/gauth.json")

# Server-side Session Storage
SESSION_DIR = os.path.join(DATA_DIR, 'sessions')
if not os.path.exists(SESSION_DIR):
    os.makedirs(SESSION_DIR, exist_ok=True)

# User Data Storage (Blocked Channels, etc.)
USERS_DIR = os.path.join(DATA_DIR, 'users')
if not os.path.exists(USERS_DIR):
    os.makedirs(USERS_DIR, exist_ok=True)

def get_user_id(request: Request, creds):
    """
    Get stable User ID (My Channel ID) using cached session or API.
    """
    uid = request.session.get('user_youtube_id')
    if uid:
        return uid
    
    if not creds or not creds.valid:
        return None
        
    try:
        service = build('youtube', 'v3', credentials=creds)
        # Fetch 'mine' channel
        response = service.channels().list(part='id', mine=True).execute()
        items = response.get('items', [])
        if items:
            uid = items[0]['id']
            request.session['user_youtube_id'] = uid
            return uid
    except Exception as e:
        print(f"Failed to get user ID: {e}")
    return None

def get_user_blocklist(user_id):
    if not user_id: return {}
    path = os.path.join(USERS_DIR, f"{user_id}_blocked.json")
    if os.path.exists(path):
        try:
            with open(path, 'r') as f:
                return json.load(f) # {channel_id: channel_name}
        except:
            return {}
    return {}

def save_user_blocklist(user_id, data):
    if not user_id: return
    path = os.path.join(USERS_DIR, f"{user_id}_blocked.json")
    with open(path, 'w') as f:
        json.dump(data, f)

def filter_blocked(videos, blocklist):
    if not blocklist: return videos
    return [v for v in videos if v.get('channel_id') not in blocklist]

def save_creds_to_session(request: Request, creds):
    session_id = request.session.get('user_session_id')
    if not session_id:
        session_id = str(uuid.uuid4())
        request.session['user_session_id'] = session_id
    
    file_path = os.path.join(SESSION_DIR, f"{session_id}.json")
    with open(file_path, 'w') as f:
        f.write(creds.to_json())

def get_creds_from_session(request: Request):
    session_id = request.session.get('user_session_id')
    if not session_id:
        return None
        
    file_path = os.path.join(SESSION_DIR, f"{session_id}.json")
    if os.path.exists(file_path):
        try:
            with open(file_path, 'r') as f:
                info = json.load(f)
            return info
        except Exception:
            return None
    return None

def clear_session_creds(request: Request):
    session_id = request.session.get('user_session_id')
    if session_id:
        file_path = os.path.join(SESSION_DIR, f"{session_id}.json")
        if os.path.exists(file_path):
            os.remove(file_path)
    request.session.clear()

# Setup
app.mount("/static", StaticFiles(directory="static"), name="static")


# Downloads Mount
DOWNLOADS_DIR = os.getenv("DOWNLOADS_DIR", os.path.join(DATA_DIR, "downloads"))
if not os.path.exists(DOWNLOADS_DIR):
    os.makedirs(DOWNLOADS_DIR, exist_ok=True)
app.mount("/downloads", StaticFiles(directory=DOWNLOADS_DIR), name="downloads")

@app.get("/healthz")
async def healthz():
    return {"status": "ok", "service": "ytlite"}

# Cache Mount
CACHE_DIR = os.path.join(DATA_DIR, "cache")
if not os.path.exists(CACHE_DIR):
    os.makedirs(CACHE_DIR)
app.mount("/cache", StaticFiles(directory=CACHE_DIR), name="cache")

# Queue Manager
queue_manager = QueueManager(DOWNLOADS_DIR, CACHE_DIR)

templates = Jinja2Templates(directory="templates")
templates.env.globals["root_path"] = ROOT_PATH

def normalize_thumb(video_id: str, thumb_url: str) -> str:
    """
    Ensure thumbnails are reachable externally by preferring YouTube CDN (hqdefault) when local-only URLs are detected.
    Maxres 404s are common；hqdefault 比較穩定。
    """
    if not video_id:
        return thumb_url or ''
    if not thumb_url:
        return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    if thumb_url.startswith('/') or 'invidious:3000' in thumb_url or 'localhost:1215' in thumb_url:
        return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    return thumb_url or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

def extract_youtube_video_id(raw: str) -> str | None:
    if not raw:
        return None

    text = raw.strip()
    if not text:
        return None

    parsed = urlparse(text)
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").strip("/")

    if host in {"youtu.be", "www.youtu.be"}:
        candidate = path.split("/")[0] if path else ""
        return candidate[:11] if len(candidate) >= 11 else None

    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        if path == "watch":
            candidate = parse_qs(parsed.query).get("v", [""])[0]
            return candidate[:11] if len(candidate) >= 11 else None

        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0] in {"shorts", "embed", "live", "v"}:
            candidate = parts[1]
            return candidate[:11] if len(candidate) >= 11 else None

    return None

# In-process cache of the shared Credentials, so a refreshed access token is
# reused until it expires instead of refreshing on every request. Keyed by the
# gauth file identity: a new file (redeploy / manual swap) invalidates it.
# Never written back to gauth.json -- that file is owned by opencode.
_shared_creds_lock = threading.Lock()
_shared_creds_cache = {"key": None, "creds": None}

def get_shared_gauth_creds():
    """Load credentials from shared OpenCode platform gauth.json (SSOT on cms.thesmart.cc)."""
    candidates = [
        GAUTH_PATH,
        os.path.join(DATA_DIR, "gauth.json"),
        "/app/config/opencode/gauth.json",
    ]
    target_path = None
    for p in candidates:
        if p and os.path.exists(p):
            target_path = p
            break
    if not target_path:
        return None

    try:
        with open(target_path, "r") as f:
            gauth_data = json.load(f)

        rt_hash = hashlib.sha256(
            str(gauth_data.get("refresh_token") or "").encode()).hexdigest()
        cache_key = (target_path, os.stat(target_path).st_mtime_ns, rt_hash)

        with _shared_creds_lock:
            if _shared_creds_cache["key"] == cache_key:
                cached = _shared_creds_cache["creds"]
                if cached is not None and cached.valid:
                    return cached
            return _build_and_refresh_shared_creds(target_path, gauth_data, cache_key)
    except Exception as e:
        print(f"[Auth] get_shared_gauth_creds error: {scrub_secrets(e)}")
        return None

def _build_and_refresh_shared_creds(target_path, gauth_data, cache_key):
    """Build (or reuse) shared Credentials and refresh if expired.

    Caller must hold _shared_creds_lock.
    """
    creds = _shared_creds_cache["creds"] if _shared_creds_cache["key"] == cache_key else None
    if creds is None:
        client_id = None
        client_secret = None
        if os.path.exists(CLIENT_SECRETS_FILE):
            try:
                with open(CLIENT_SECRETS_FILE, "r") as f:
                    web = json.load(f).get("web", {})
                    client_id = web.get("client_id")
                    client_secret = web.get("client_secret")
            except Exception as se:
                print(f"[Auth] Failed to load client_secret: {se}")

        client_id = os.getenv("GOOGLE_CLIENT_ID", client_id)
        client_secret = os.getenv("GOOGLE_CLIENT_SECRET", client_secret)

        # Without an expiry google-auth reports any stored access token as
        # valid forever, so a stale file shadowed session login and only failed
        # later inside the API call. expires_at is epoch ms; google-auth wants
        # naive UTC. Missing/unparseable expires_at => treat as expired.
        expires_at = gauth_data.get("expires_at")
        if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
            expiry = datetime.datetime.fromtimestamp(
                expires_at / 1000, datetime.timezone.utc).replace(tzinfo=None)
        else:
            expiry = datetime.datetime(1970, 1, 1)

        creds = Credentials(
            token=gauth_data.get("access_token"),
            refresh_token=gauth_data.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            expiry=expiry
        )
        _shared_creds_cache["key"] = cache_key
        _shared_creds_cache["creds"] = creds

    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(GoogleRequest())
            print("[Auth] Shared gauth refreshed successfully")
        except Exception as ref_err:
            print(f"[Auth] Shared gauth refresh FAILED ({target_path}): "
                  f"error_type={type(ref_err).__name__} detail={scrub_secrets(ref_err)}")
            return None
    return creds if creds.valid else None

def get_creds(request: Request):
    # 1. Prefer shared platform gauth (cms.thesmart.cc SSO)
    shared_creds = get_shared_gauth_creds()
    if shared_creds and shared_creds.valid:
        return shared_creds

    # 2. Fallback to session creds
    info = get_creds_from_session(request)
    if info:
        try:
            creds = Credentials.from_authorized_user_info(info, SCOPES)
            
            if creds and creds.expired and creds.refresh_token:
                print(f"[Auth] Access token expired, refreshing... (Session ID: {request.session.get('user_session_id')})")
                try:
                    creds.refresh(GoogleRequest())
                    save_creds_to_session(request, creds)
                    print("[Auth] Refresh successful")
                except Exception as refresh_err:
                    print(f"[Auth] Refresh FAILED: error_type={type(refresh_err).__name__} "
                          f"detail={scrub_secrets(refresh_err)}")
                    return None
            
            return creds
        except Exception as e:
            print(f"Auth Error in get_creds: {e}")
            return None
    # print(f"[Auth] No session info found. ID: {request.session.get('user_session_id')}")
    return None

@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request, response: Response):
    # Force no-cache to prevent browser caching issues
    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    
    response = templates.TemplateResponse(request, "index.html", {"logged_in": logged_in})
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get("/privacy", response_class=HTMLResponse)
async def privacy_page(request: Request):
    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    return templates.TemplateResponse(request, "privacy.html", {"logged_in": logged_in})

@app.get("/terms", response_class=HTMLResponse)
async def terms_page(request: Request):
    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    return templates.TemplateResponse(request, "terms.html", {"logged_in": logged_in})

@app.get("/login")
async def login(request: Request):
    creds = get_creds(request)
    if creds and creds.valid:
        return redirect_to("/")

    if not os.path.exists(CLIENT_SECRETS_FILE):
        return "Error: client_secret.json not found in /app/data/"
        
    flow = google_auth_oauthlib.flow.Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE, SCOPES)
    
    # Determined dynamically from request (thanks to ProxyHeadersMiddleware)
    # OR overridden by env var if things get tricky
    if CLIENT_BASE_URL:
        redirect_uri = f"{CLIENT_BASE_URL}/oauth2callback"
    else:
        redirect_uri = str(request.url_for('oauth2callback'))
        
    # Force HTTPS if behind proxy but request looks http (common issue)
    if "https://" in str(request.base_url) or request.headers.get("x-forwarded-proto") == "https":
        redirect_uri = redirect_uri.replace("http://", "https://")

    flow.redirect_uri = redirect_uri
    
    authorization_url, state = flow.authorization_url(
        access_type='offline',
        prompt='consent')
    
    request.session['state'] = state
    request.session['redirect_uri'] = redirect_uri
    request.session['code_verifier'] = flow.code_verifier
    return RedirectResponse(authorization_url)

@app.get("/oauth2callback")
async def oauth2callback(request: Request):
    state = request.session.get('state')
    if not state:
        return "Error: Session state missing."
    code_verifier = request.session.get('code_verifier')
    if not code_verifier:
        return "Error: Session code verifier missing."
    redirect_uri = request.session.get('redirect_uri')
    if not redirect_uri:
        return "Error: Session redirect URI missing."
    
    flow = google_auth_oauthlib.flow.Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE, SCOPES, state=state, code_verifier=code_verifier,
        autogenerate_code_verifier=False)
    flow.redirect_uri = redirect_uri
    
    # Use the authorization server's response to fetch the OAuth 2.0 token.
    authorization_response = redirect_uri
    if request.query_params:
        authorization_response = f"{redirect_uri}?{urlencode(list(request.query_params.multi_items()))}"
    # If using http, ensure library allows insecure
    os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = '1'
    os.environ['OAUTHLIB_RELAX_TOKEN_SCOPE'] = '1'
    
    flow.fetch_token(authorization_response=authorization_response)
    creds = flow.credentials
    
    # Save credentials
    # Save credentials to session instead of file
    # Save credentials to session file
    save_creds_to_session(request, creds)
        
    return redirect_to("/")

import asyncio
import random

# ... (imports) ...

@app.get("/logout")
async def logout(request: Request):
    # if os.path.exists(TOKEN_PATH):
    #     os.remove(TOKEN_PATH)
    clear_session_creds(request)
    return redirect_to("/")

from googleapiclient.discovery import build

def scrub_secrets(text):
    """Strip anything token-shaped before it reaches a log line."""
    s = str(text)
    s = re.sub(r'((?:access_token|refresh_token|id_token|client_secret|key|token|code)=)[^&\s"\']+',
               r'\1<redacted>', s, flags=re.IGNORECASE)
    s = re.sub(r'\b(ya29|1//|AIza)[A-Za-z0-9_\-\.]+', '<redacted>', s)
    return s[:300]


def classify_upstream(resp, expect_list=True):
    """Return (data, error_message). error_message is None ONLY on a genuine success.

    An upstream failure and a genuinely-empty result MUST NOT share one output:
    success -> (list, None)            e.g. ([], None) means 'really no results'
    failure -> (None, '<why>')         never an empty list
    """
    if resp.status_code != 200:
        return None, f"上游服務回應 HTTP {resp.status_code}"
    try:
        data = resp.json()
    except Exception as e:
        return None, f"上游回應無法解析（{type(e).__name__}）"
    if expect_list and not isinstance(data, list):
        detail = ""
        if isinstance(data, dict) and data.get("error"):
            detail = f"：{scrub_secrets(data.get('error'))[:120]}"
        return None, f"上游服務回報錯誤{detail}"
    return data, None


def fetch_subscriptions_internal(credentials, max_results=500):
    """Fetch user subscriptions from YouTube API."""
    try:
        service = build('youtube', 'v3', credentials=credentials)
        items = []
        next_page_token = None
        
        while len(items) < max_results:
            request = service.subscriptions().list(
                part="snippet",
                mine=True,
                maxResults=min(50, max_results - len(items)),
                pageToken=next_page_token
            )
            response = request.execute()
            
            for item in response.get('items', []):
                items.append({
                    "title": item['snippet']['title'],
                    "channelId": item['snippet']['resourceId']['channelId'],
                    "thumbnail": item['snippet']['thumbnails']['default']['url']
                })
            
            next_page_token = response.get('nextPageToken')
            if not next_page_token:
                break
                
        print(f"[subscriptions] source=google-api status=ok fetched={len(items)}")
        return items
    except Exception as e:
        print(f"[subscriptions] source=google-api status=UPSTREAM_FAIL "
              f"error_type={type(e).__name__} detail={scrub_secrets(e)}")
        # A revoked-but-unexpired access token surfaces as HTTP 401 from the
        # API, not as a RefreshError; both mean the user must sign in again.
        auth_expired = (
            isinstance(e, google.auth.exceptions.RefreshError)
            or (isinstance(e, HttpError) and getattr(e.resp, "status", None) == 401)
        )
        raise SubscriptionsUnavailable(
            type(e).__name__,
            auth_expired=auth_expired,
        ) from e

@app.get("/api/subscriptions")
async def get_subscriptions(request: Request):
    creds = get_creds(request)
    if not creds or not creds.valid:
        # login_required (not auth_expired): no creds at all could equally be
        # a never-logged-in or logged-out user; the UI shows /login either way.
        return {"error": "Not logged in", "login_required": True}
    
    try:
        subs = fetch_subscriptions_internal(creds)
    except SubscriptionsUnavailable as e:
        # Upstream failed. Do NOT return an empty list -- that is the bug this fixes.
        return {"subscriptions": None, "error": e.user_message(),
                "auth_expired": e.auth_expired}
    return {"subscriptions": subs} # Return object to match frontend expectation

import pydantic

class SubscriptionAction(pydantic.BaseModel):
    action: str
    channelId: str

@app.post("/api/subscription_action")
async def subscription_action(request: Request, body: SubscriptionAction):
    creds = get_creds(request)
    if not creds or not creds.valid:
        return {"error": "Not logged in"}
    
    try:
        service = build('youtube', 'v3', credentials=creds)
        if body.action == 'subscribe':
            service.subscriptions().insert(
                part="snippet",
                body={
                    "snippet": {
                        "resourceId": {
                            "kind": "youtube#channel",
                            "channelId": body.channelId
                        }
                    }
                }
            ).execute()
        elif body.action == 'unsubscribe':
            # Need to find subscription ID first
            sub_list = service.subscriptions().list(
                part="id",
                mine=True,
                forChannelId=body.channelId
            ).execute()
            
            for item in sub_list.get('items', []):
                service.subscriptions().delete(id=item['id']).execute()
        
        return {"status": "success"}
    except HttpError as e:
        # Robustly check for subscriptionDuplicate
        is_duplicate = False
        try:
            content = e.content.decode() if isinstance(e.content, bytes) else str(e.content)
            if "subscriptionDuplicate" in content:
                is_duplicate = True
            else:
                error_details = json.loads(content)
                reason = error_details.get("error", {}).get("errors", [{}])[0].get("reason")
                if reason == "subscriptionDuplicate":
                    is_duplicate = True
        except:
            if "subscriptionDuplicate" in str(e):
                is_duplicate = True

        if is_duplicate:
            return {"status": "success", "note": "Already subscribed"}
            
        print(f"Sub Action API Error: {e}")
        return {"error": str(e)}
    except Exception as e:
        print(f"Sub Action Error: {e}")
        return {"error": str(e)}

class BlockAction(pydantic.BaseModel):
    action: str # 'block' or 'unblock'
    channelId: str
    channelName: str = ""

@app.post("/api/block_channel")
async def block_channel(request: Request, body: BlockAction):
    creds = get_creds(request)
    if not creds: return {"error": "Not logged in"}
    
    user_id = get_user_id(request, creds)
    if not user_id: return {"error": "Could not identify user"}
    
    blocklist = get_user_blocklist(user_id)
    
    if body.action == 'block':
        blocklist[body.channelId] = body.channelName or "Unknown"
    elif body.action == 'unblock':
        if body.channelId in blocklist:
            del blocklist[body.channelId]
            
    save_user_blocklist(user_id, blocklist)
    return {"status": "success", "blocked": blocklist}

@app.get("/api/blocked_channels")
async def get_blocked_channels(request: Request):
    creds = get_creds(request)
    if not creds: return {"error": "Not logged in"}
    user_id = get_user_id(request, creds)
    return get_user_blocklist(user_id)

@app.get("/api/videos")
async def get_videos(request: Request, category: str = "all", pageToken: str = ""):
    """
    Proxy request to Invidious API.
    """
    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    
    # Load Blocklist
    blocklist = {}
    if logged_in:
        user_id = get_user_id(request, creds)
        blocklist = get_user_blocklist(user_id)
    
    print(f"[get_videos] category={category}, logged_in={logged_in}, pageToken={pageToken}, blocked_count={len(blocklist)}")

    async with httpx.AsyncClient() as client:
        try:
            # PERSONALIZED FEED LOGIC
            feed_videos = []
            
            # If Logged In + Category All -> SHOW ONLY SUBSCRIPTIONS (Random Shuffle Feed)
            if category == 'all' and logged_in:
                # 1. Get Subscriptions
                try:
                    subs = fetch_subscriptions_internal(creds, max_results=50)
                except SubscriptionsUnavailable as e:
                    print(f"[get_videos] feed=ABORT reason=subscriptions_unavailable detail={e}")
                    return {"videos": [],
                            "error": e.user_message(),
                            "auth_expired": e.auth_expired,
                            "upstream_failed": not e.auth_expired}
                if subs:
                    # 2. Pick Random 10 Channels (Increased from 5 for better feed)
                    targets = random.sample(subs, k=min(len(subs), 10))
                    
                    # 3. Fetch Latest Videos Concurrently
                    tasks = []
                    for sub in targets:
                        url = f"{INVIDIOUS_API_URL}/api/v1/channels/{sub['channelId']}"
                        tasks.append(client.get(url))
                    
                    results = await asyncio.gather(*tasks, return_exceptions=True)

                    ch_ok = sum(1 for r in results
                                if isinstance(r, httpx.Response) and r.status_code == 200)
                    ch_fail = len(results) - ch_ok
                    for res in results:
                        if isinstance(res, httpx.Response) and res.status_code == 200:
                            data = res.json()
                            author_name = data.get('author', 'Unknown')
                            author_id = data.get('authorId', '')
                            
                            for item in data.get('latestVideos', [])[:5]: # Top 5 per channel
                                # Block Check
                                if item.get('authorId') in blocklist: continue

                                try:
                                    if 'videoId' not in item: continue
                                    
                                    # ... helper to process thumbnail ...
                                    thumb = normalize_thumb(item.get('videoId', ''), item.get('videoThumbnails', [{}])[0].get('url', ''))
                                    
                                    feed_videos.append({
                                        "id": item.get('videoId'),
                                        "title": item.get('title', 'Untitled'),
                                        "uploader": author_name,
                                        "channel_id": author_id,
                                        "thumbnail": thumb,
                                        "view_count": item.get('viewCount', 0),
                                        "published": item.get('published', 0) # For sorting
                                    })
                                except Exception as e:
                                    print(f"Error parsing feed item: {e}")
                                    continue

                    print(f"[get_videos] feed channels ok={ch_ok} fail={ch_fail} "
                          f"videos={len(feed_videos)}")
                    if ch_ok == 0 and ch_fail > 0:
                        # Every channel failed -> upstream is down, NOT 'no new videos'.
                        return {"videos": [],
                                "error": f"上游影片服務暫時不可用（{ch_fail} 個頻道全數失敗）",
                                "upstream_failed": True}
            
            # PUBLIC SEARCH LOGIC (Only if NOT (all + logged_in))
            search_videos = []
            run_search = True
            
            if category == 'all' and logged_in:
                run_search = False
                
            if run_search:
                url = ""
                if category == 'all':
                    url = f"{INVIDIOUS_API_URL}/api/v1/search?q=台灣+熱門&sort_by=relevance&type=video"
                else:
                    # Generic Search / Custom Nav
                    # Default to treating category as a search query
                    nav_query = category
                    sort_by = "relevance"
                    features = ""
                    
                    if logged_in:
                        user_id = get_user_id(request, creds)
                        nav_items = get_user_nav(user_id)
                        for item in nav_items:
                            if item['id'] == category:
                                nav_query = item['query']
                                # Basic heuristic for sort/features based on query keywords if needed, 
                                # but for now let's just use the query. 
                                # If users want "Live", they should put "Live" in the query or we can add settings later.
                                # For legacy default IDs, we might want to preserve behavior IF they haven't been customized,
                                # but get_user_nav returns the objects with "query" inside them.
                                # The default objects have: query="台灣新聞", query="台灣直播", etc.
                                # So simply using the query from the object is correct.
                                break

                    # Construct URL
                    # Note: We might want to handle 'live' feature if query contains '直播' or 'live', 
                    # but Invidious search usually handles 'features=live' separately.
                    # For now, simplistic approach:
                    url = f"{INVIDIOUS_API_URL}/api/v1/search?q={nav_query}&type=video"
                    
                    # Special handling for legacy defaults if they are still using original queries?
                    # No, the goal is FULL customization.
                    # However, "Live" usually needs `&features=live` to be strictly live.
                    # If the user sets query "game live", they might expect live streams.
                    # Adding a simple check:
                    if "直播" in nav_query or "live" in nav_query.lower():
                         url += "&features=live"
                    if "新聞" in nav_query or "news" in nav_query.lower():
                         url += "&sort_by=upload_date" # News usually necessitates recency
            
                if pageToken:
                    url += f"&page={pageToken}"
                
                resp = await client.get(url)
                data, up_err = classify_upstream(resp, expect_list=True)
                if up_err:
                    print(f"[get_videos] category={category} status=UPSTREAM_FAIL "
                          f"http={resp.status_code} detail={up_err}")
                    return {"videos": [], "error": up_err, "upstream_failed": True}

                print(f"[get_videos] category={category} status=ok items={len(data)}")
                if isinstance(data, list):
                    for item in data:
                         if 'videoId' not in item or 'title' not in item: continue
                         
                         # Block Check
                         if item.get('authorId') in blocklist: continue

                         # ... same thumb logic ...
                         thumbnails = item.get('videoThumbnails', [])
                         thumb = normalize_thumb(item.get('videoId', ''), thumbnails[0].get('url', '') if thumbnails else '')

                         search_videos.append({
                            "id": item['videoId'],
                            "title": item['title'],
                            "uploader": item.get('author', 'Unknown'),
                            "channel_id": item.get('authorId', ''),
                            "thumbnail": thumb,
                            "view_count": item.get('viewCount', 0)
                        })

            # MERGE & SHUFFLE
            # If we have feed videos, show them first, mixed with some popular ones
            final_list = feed_videos + search_videos
            # Remove duplicates
            seen = set()
            unique_list = []
            for v in final_list:
                if v['id'] not in seen:
                    unique_list.append(v)
                    seen.add(v['id'])
            
            # If we have personalized content, maybe shuffle a bit or just return
            return {"videos": unique_list, "nextPageToken": str(int(pageToken)+1) if pageToken and pageToken.isdigit() else "2"}
            
        except Exception as e:
            print(f"[get_videos] category={category} status=EXCEPTION "
                  f"error_type={type(e).__name__} detail={scrub_secrets(e)}")
            return {"videos": [],
                    "error": f"上游服務連線失敗（{type(e).__name__}）",
                    "upstream_failed": True}

@app.get("/search")
async def search_page(request: Request, q: str):
    direct_video_id = extract_youtube_video_id(q)
    if direct_video_id:
        print(f"[search] direct video url detected: {q} -> {direct_video_id}")
        return redirect_to(f"/?v={direct_video_id}&list=dynamic_result", status_code=307)

    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    
    blocklist = {}
    if logged_in:
        user_id = get_user_id(request, creds)
        blocklist = get_user_blocklist(user_id)

    videos = []
    search_error = None
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.get(
                f"{INVIDIOUS_API_URL}/api/v1/search",
                params={"q": q, "type": "video", "sort_by": "relevance"}
            )
            data, up_err = classify_upstream(resp, expect_list=True)
            if up_err:
                print(f"[search] q='{q}' status=UPSTREAM_FAIL http={resp.status_code} detail={up_err}")
                return templates.TemplateResponse(
                    request, "results.html",
                    {"query": q, "videos": [], "logged_in": logged_in, "error": up_err})

            print(f"[search] q='{q}' status=ok items={len(data)}")
            for item in data:
                if 'videoId' not in item or 'title' not in item:
                    continue
                
                # Block Check
                if item.get('authorId') in blocklist: continue

                thumbnails = item.get('videoThumbnails', [])
                thumb = normalize_thumb(item.get('videoId', ''), thumbnails[0].get('url', '') if thumbnails else '')

                videos.append({
                    "id": item['videoId'],
                    "title": item['title'],
                    "uploader": item.get('author', 'Unknown'),
                    "channel_id": item.get('authorId', ''),
                    "thumbnail": thumb,
                    "view_count": item.get('viewCount', 0)
                })
        except Exception as e:
            print(f"[search] q='{q}' status=EXCEPTION "
                  f"error_type={type(e).__name__} detail={scrub_secrets(e)}")
            search_error = f"上游服務連線失敗（{type(e).__name__}）"
            videos = []

    return templates.TemplateResponse(
        request, "results.html",
        {"query": q, "videos": videos, "logged_in": logged_in, "error": search_error})


@app.get("/channel")
async def channel_page(request: Request, c: str, name: str = ""):
    """
    Channel landing page to show latest videos.
    Query params:
      - c: channelId (Invidious authorId/YouTube channel ID)
      - name: optional channel title for display
    """
    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    return templates.TemplateResponse(request, "channel.html", {"channel_id": c, "channel_name": name, "logged_in": logged_in})

@app.get("/channel/")
async def channel_page_slash(request: Request, c: str = "", name: str = ""):
    # trailing slash fallback
    if not c:
        raise HTTPException(status_code=400, detail="channelId is required")
    return await channel_page(request, c, name)

# --- Playlist Routes ---

@app.get("/playlist")
async def playlist_page(request: Request, list: str):
    """
    Playlist page.
    """
    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    return templates.TemplateResponse(request, "playlist.html", {"playlist_id": list, "logged_in": logged_in})

@app.get("/api/playlist/{playlistId}")
async def get_playlist_details(playlistId: str):
    """
    Fetch full playlist details from Invidious.
    """
    async with httpx.AsyncClient() as client:
        try:
            url = f"{INVIDIOUS_API_URL}/api/v1/playlists/{playlistId}"
            resp = await client.get(url)
            data = resp.json()
            
            videos = []
            for item in data.get('videos', []):
                 thumb = normalize_thumb(item.get('videoId', ''), item.get('videoThumbnails', [{}])[0].get('url', ''))
                 videos.append({
                     "id": item.get('videoId'),
                     "title": item.get('title'),
                     "uploader": item.get('author'),
                     "channel_id": data.get('authorId'), # Usually playlist author
                     "thumbnail": thumb,
                     "view_count": item.get('index', 0) # Index in playlist
                 })
            
            info = {
                "title": data.get('title'),
                "author": data.get('author'),
                "authorId": data.get('authorId'),
                "description": data.get('description', ''),
                "viewCount": data.get('viewCount', 0),
                "updated": data.get('updated', ''),
                "videoCount": data.get('videoCount', 0),
                "thumbnail": data.get('playlistThumbnail'),
                "videos": videos
            }
            return info
        except Exception as e:
            print(f"playlist_details error: {e}")
            return {"error": str(e)}


@app.get("/api/channel/{channelId}")
async def get_channel_details(channelId: str):
    """
    Fetch full channel details from Invidious.
    """
    async with httpx.AsyncClient() as client:
        try:
            url = f"{INVIDIOUS_API_URL}/api/v1/channels/{channelId}"
            resp = await client.get(url)
            data = resp.json()
            
            # Process videos
            videos = []
            for item in data.get('latestVideos', []):
                thumb = normalize_thumb(item.get('videoId', ''), item.get('videoThumbnails', [{}])[0].get('url', ''))
                videos.append({
                    "id": item.get('videoId'),
                    "title": item.get('title', ''),
                    "uploader": data.get('author', ''),
                    "channel_id": channelId,
                    "thumbnail": thumb,
                    "view_count": item.get('viewCount', 0),
                    "published": item.get('publishedText', '')
                })

            # Extract Profile Info
            banner = None
            if data.get('authorBanners'):
                banner = data['authorBanners'][0]['url']
            
            avatar = ""
            if data.get('authorThumbnails'):
                avatar = data['authorThumbnails'][-1]['url'] # High res

            info = {
                "title": data.get('author'),
                "id": data.get('authorId'),
                "description": data.get('description'),
                "subCount": data.get('subCount', 0),
                "totalViews": data.get('totalViews', 0),
                "banner": banner,
                "avatar": avatar,
                "videos": videos
            }
            return info
        except Exception as e:
            print(f"channel_details error: {e}")
            return {"error": str(e)}

@app.get("/api/channel/{channelId}/playlists")
async def get_channel_playlists(channelId: str):
    """
    Fetch playlists of a channel.
    """
    async with httpx.AsyncClient() as client:
        try:
            # Invidious often paginates, but /playlists usually returns first batch
            url = f"{INVIDIOUS_API_URL}/api/v1/channels/{channelId}/playlists"
            resp = await client.get(url)
            data = resp.json()
            
            playlists = []
            if isinstance(data, dict) and data.get('playlists'):
                 items = data['playlists']
            elif isinstance(data, list):
                 items = data
            else:
                 items = []
                 
            for item in items:
                # Basic normalization
                playlists.append({
                    "id": item.get('playlistId'),
                    "title": item.get('title'),
                    "thumbnail": item.get('playlistThumbnail') or '',
                    "count": item.get('videoCount', 0)
                })
            return {"playlists": playlists}
        except Exception as e:
            print(f"channel_playlists error: {e}")
            return {"playlists": [], "error": str(e)}

@app.get("/api/channel_videos")
async def channel_videos(channelId: str):
    # Backward compatibility or valid partial fetch
    return await get_channel_details(channelId)

@app.get("/api/get_stream")
async def get_stream_proxy(request: Request, v: str):
    """
    Fetch video details from Invidious and return the best stream URL.
    """
    creds = get_creds(request)
    blocklist = {}
    if creds:
        user_id = get_user_id(request, creds)
        blocklist = get_user_blocklist(user_id)

    async with httpx.AsyncClient() as client:
        try:
            url = f"{INVIDIOUS_API_URL}/api/v1/videos/{v}"
            resp = await client.get(url)
            data = resp.json()
            
            # Find adaptiveFormats or formatStreams
            # We prefer mp4 and 720p/360p for legacy support
            streams = data.get('formatStreams', [])
            best_stream = None
            
            # Try formatStreams (combined)
            for s in streams:
                if s.get('container') == 'mp4':
                    best_stream = s.get('url')
                    break 
            
            # If no combined streams, try adaptive (will only be video or audio, but better than nothing)
            if not best_stream:
                adaptive = data.get('adaptiveFormats', [])
                for a in adaptive:
                    if a.get('container') == 'mp4' and a.get('type', '').startswith('video'):
                        best_stream = a.get('url')
                        break
            
            # Metadata for UI
            info = {
                "title": data.get('title'),
                "uploader": data.get('author'),
                "channel_id": data.get('authorId'),
                "description": data.get('description', '')[:200] + "...",
                "view_count": data.get('viewCount')
            }

            # Related Videos
            related = []
            
            for item in data.get('recommendedVideos', []):
                if 'videoId' not in item or 'title' not in item: continue
                
                # Block Check
                if item.get('authorId') in blocklist: continue
                
                thumbnails = item.get('videoThumbnails', [])
                thumb = normalize_thumb(item.get('videoId', ''), thumbnails[0].get('url', '') if thumbnails else '')
                
                related.append({
                    "id": item['videoId'],
                    "title": item['title'],
                    "uploader": item.get('author', 'Unknown'),
                    "channel_id": item.get('authorId', ''),
                    "thumbnail": thumb,
                    "view_count": item.get('viewCount', 0)
                })
            
            if not best_stream:
                 return {"error": "No suitable stream found", "info": info, "related_videos": related}

            # Proxy the stream via our own server to bypass IP/Domain restrictions
            import urllib.parse
            encoded_url = urllib.parse.quote(best_stream)
            proxied_url = f"/api/stream_proxy?url={encoded_url}"

            return {
                "stream_url": proxied_url,
                "info": info,
                "mime_type": "video/mp4",
                "related_videos": related
            }

        except Exception as e:
            return {"error": str(e)}

@app.get("/api/stream_proxy")
async def stream_proxy(url: str, request: Request):
    """
    Proxy video stream to bypass CORS and IP restrictions.
    """
    import sys
    print(f"[Proxy] Request for: {url[:80]}...", flush=True)
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://www.youtube.com/",
    }
    
    range_header = request.headers.get("Range")
    if range_header:
        headers["Range"] = range_header
        print(f"[Proxy] Range: {range_header}", flush=True)

    async def generate():
        client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
        try:
            print(f"[Proxy] Connecting...", flush=True)
            async with client.stream("GET", url, headers=headers) as resp:
                print(f"[Proxy] Status: {resp.status_code}", flush=True)
                
                if resp.status_code >= 400:
                    print(f"[Proxy] Error: {resp.status_code}", flush=True)
                    yield b""
                    return
                
                chunk_num = 0
                async for chunk in resp.aiter_bytes(chunk_size=64*1024):
                    chunk_num += 1
                    if chunk_num == 1:
                        print(f"[Proxy] Streaming started, first chunk: {len(chunk)} bytes", flush=True)
                    yield chunk
                    
                print(f"[Proxy] Complete: {chunk_num} chunks", flush=True)
        except Exception as e:
            print(f"[Proxy] Error: {e}", flush=True)
            yield b""
        finally:
            await client.aclose()
    
    # CORS headers to allow browser access
    response_headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Range",
        "Accept-Ranges": "bytes",
        "Content-Type": "video/mp4",
    }
    
    print(f"[Proxy] Returning StreamingResponse", flush=True)
    return StreamingResponse(
        generate(),
        media_type="video/mp4",
        headers=response_headers
    )

@app.get("/manage/subscriptions", response_class=HTMLResponse)
async def manage_subscriptions(request: Request):
    creds = get_creds(request)
    if not creds or not creds.valid:
        return redirect_to("/login")
    
    logged_in = True
    subs_error = None
    try:
        subs = fetch_subscriptions_internal(creds, max_results=200) # Fetch more for manager
    except SubscriptionsUnavailable as e:
        subs = []
        subs_error = e.user_message()

    items = []
    if subs:
        items = subs # Already in correct format: {title, channelId, thumbnail}

    return templates.TemplateResponse(request, "manager.html", {
        "logged_in": logged_in,
        "title": "訂閱管理",
        "view_type": "subscriptions",
        "items": items,
        "error": subs_error
    })

@app.get("/manage/blocked", response_class=HTMLResponse)
async def manage_blocked(request: Request):
    creds = get_creds(request)
    if not creds or not creds.valid:
        return redirect_to("/login")
    
    logged_in = True
    user_id = get_user_id(request, creds)
    blocklist = get_user_blocklist(user_id) # {id: name}
    
    items = []
    for cid, name in blocklist.items():
        items.append({
            "title": name,
            "channelId": cid,
            "thumbnail": "" # No thumb stored for blocks
        })
        
    return templates.TemplateResponse(request, "manager.html", {
        "logged_in": logged_in,
        "title": "封鎖管理",
        "view_type": "blocked",
        "items": items
    })

# --- Navigation Management ---

def get_user_nav(user_id):
    path = os.path.join(DATA_DIR, 'users', f"{user_id}_nav.json")
    if os.path.exists(path):
        try:
            with open(path, 'r') as f:
                return json.load(f)
        except:
            return []
    
    # Default Nav
    return [
        {"id": "news", "title": "新聞", "query": "台灣新聞", "is_fixed": False},
        {"id": "live", "title": "直播", "query": "台灣直播", "is_fixed": False},
        {"id": "podcast", "title": "Podcast", "query": "Podcast", "is_fixed": False}
    ]

def save_user_nav(user_id, nav_items):
    path = os.path.join(DATA_DIR, 'users', f"{user_id}_nav.json")
    with open(path, 'w') as f:
        json.dump(nav_items, f)

class NavUpdate(pydantic.BaseModel):
    items: list

@app.get("/api/nav")
def get_nav(request: Request):
    creds = get_creds(request)
    if not creds: return []
    user_id = get_user_id(request, creds)
    return get_user_nav(user_id)

@app.post("/api/nav")
async def update_nav(request: Request, body: NavUpdate):
    creds = get_creds(request)
    if not creds: return {"error": "Not logged in"}
    user_id = get_user_id(request, creds)
    save_user_nav(user_id, body.items)
    return {"status": "success"}

@app.get("/manage/nav", response_class=HTMLResponse)
async def manage_nav(request: Request):
    creds = get_creds(request)
    if not creds or not creds.valid:
        return redirect_to("/login")
    
    logged_in = True
    user_id = get_user_id(request, creds)
    items = get_user_nav(user_id)
    
    return templates.TemplateResponse(request, "nav_manager.html", {
        "logged_in": logged_in,
        "items": items
    })

# --- Download API ---

class DownloadRequest(pydantic.BaseModel):
    id: str
    title: str
    format: str = "mp3" # mp3 or mp4
    type: str = "video" # video or playlist
    is_cache: bool = False

@app.post("/api/download")
async def start_download(job: DownloadRequest):
    # For now, we only support single video downloads in MVP
    job_id = queue_manager.add_job(job.id, job.title, job.format, job.type, job.is_cache)
    return {"status": "queued", "job_id": job_id}

@app.get("/api/downloads")
async def get_downloads():
    jobs = queue_manager.get_jobs()
    # Filter out cache jobs from public list
    return [j for j in jobs if not j.get('is_cache', False)]

@app.get("/api/download/status/{job_id}")
async def get_download_status(job_id: str):
    """Get status of a specific download job"""
    jobs = queue_manager.get_jobs()
    job = next((j for j in jobs if j['job_id'] == job_id), None)
    
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    return job

@app.delete("/api/downloads/{job_id}")
async def cancel_download(job_id: str, purge: bool = False):
    """Remove a job from the list. Delete the file from disk only if purge=true.

    purge defaults to FALSE: tidying the list must never be able to destroy data.
    A caller that genuinely wants the bytes gone has to say so. The response
    reports what actually happened instead of always claiming "deleted", so a
    duplicate request is distinguishable from a real one.
    """
    queue_manager.cancel_job(job_id)
    result = queue_manager.clear_job(job_id, purge=purge)
    if not result['removed']:
        return {"status": "not_found", "removed": False, "purged": False}
    return {
        "status": "purged" if result['purged'] else "removed_from_list",
        "removed": True,
        "purged": result['purged'],
        "purge_error": result['error'],
    }

@app.get("/api/download_file/{job_id}")
async def download_file(job_id: str):
    # Find job
    jobs = queue_manager.get_jobs()
    job = next((j for j in jobs if j['job_id'] == job_id), None)
    
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
        
    # Check for file path (prefer 'file_path', fallback to 'filename')
    file_path = job.get('file_path') or job.get('filename')

    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File deleted from server")

    # Determine friendly filename for user
    # Use title but sanitize it slightly to be safe
    raw_title = job.get('title', 'download')
    # Keep alphanumeric, spaces, dashes, underscores, and dots (except leading dots)
    safe_chars = "".join([c for c in raw_title if c.isalnum() or c in (' ', '-', '_', '.', '(', ')', '[', ']')])
    safe_title = safe_chars.strip() or "download"
    
    ext = os.path.splitext(file_path)[1]
    if not ext:
        ext = '.mp4' # fallback
        
    friendly_name = f"{safe_title}{ext}"
    
    return FileResponse(
        path=file_path, 
        filename=friendly_name, 
        media_type='application/octet-stream'
    )

@app.get("/downloads", response_class=HTMLResponse)
async def downloads_page(request: Request):
    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    return templates.TemplateResponse(request, "downloads.html", {"logged_in": logged_in})

class OpenFolderRequest(pydantic.BaseModel):
    path: str = ""

@app.post("/api/open_downloads_folder")
async def open_downloads_folder_api(body: OpenFolderRequest = OpenFolderRequest()):
    """
    Signal the host (WSL) to open the download folder via a shared file trigger.
    Since Docker cannot launch explorer.exe, we write a signal file that a host script watches.
    If 'path' is provided in body, we ask the host to open THAT path (e.g. E:\).
    Otherwise we open the internal server downloads folder.
    """
    try:
        # Create a signal file in the app root (mapped to src/middleware on host)
        # This volume is owned by the user so permissions should be fine.
        base_dir = os.path.dirname(os.path.abspath(__file__))
        if not os.path.exists(base_dir):
            os.makedirs(base_dir)
            
        signal_file = os.path.join(base_dir, "OPEN_DOWNLOADS.signal")
        
        target_path = body.path
        if not target_path:
             target_path = os.path.abspath(DOWNLOADS_DIR)
        
        # Write the target path into the signal file for the watcher to read
        print(f"Propagating signal to host via file: {signal_file}")
        with open(signal_file, "w") as f:
            f.write(target_path)
            f.flush()
            os.fsync(f.fileno())
            
        print(f"Signal file created at {signal_file} with target: {target_path}")
        
        # Fallback: If running locally (not docker), we can still try standard open
        # just in case the watcher isn't running or needed, BUT only if it is a local path.
        # If it is a Windows path (E:\), python running in WSL can't easily open it WITHOUT explorer.exe
        # but explorer.exe CAN open E:\ directly.
        if "microsoft-standard" in os.uname().release:
             # Check if we are NOT in docker (heuristic)
             if not os.path.exists("/.dockerenv"):
                 import subprocess
                 
                 if target_path == "EXPLORER":
                     # User just wants to open a default Explorer window
                     # Using cmd /c start is often more robust in WSL
                     subprocess.run(["cmd.exe", "/C", "start", "explorer"])
                 else:
                     path_arg = target_path
                     # If it is a WSL path, convert to Windows format
                     if target_path.startswith("/"):
                         try:
                            path_arg = subprocess.check_output(["wslpath", "-w", target_path]).strip().decode('utf-8')
                         except:
                            pass # Keep as is if conversion fails
                     
                     subprocess.run(["explorer.exe", path_arg])

        return {"status": "success", "message": "Request sent to host"}
    except Exception as e:
        print(f"Failed to signal folder open: {e}")
        return {"status": "error", "message": str(e)}


# ===========================================================================
# AI Studio -- generic visual-AI collection & review workbench
#
# Implements REQ-1 (queue) and REQ-3 (single-keystroke review) of
# dginfra-cli/plans/pipeline_fall-detection-end2end. Persistence and the topic
# profile registry live in ai_studio.py; this section is HTTP only.
#
# ROUTE NAMING. The plan's API table (design.md sect. 3.2) says
# /api/v1/fall-studio/*, written before sect. 7 generalised the pipeline to
# arbitrary topics. `/ai-studio` is the canonical prefix and `/fall-studio` is
# registered as an alias on every route so the older contract keeps working;
# both are the SAME handler, not a copy, so they cannot drift.
# ===========================================================================

import ai_studio

# Sits in the same bind-mounted volume as the rest of the user's data, so the
# local orchestrator (dginfra-cli) can open the same file from the host.
AI_STUDIO_DB = os.path.join(DATA_DIR, "ai_studio.sqlite3")
ai_store = ai_studio.AiStudioStore(AI_STUDIO_DB)


def _resolve_topic(topic_id):
    """Map a topic id to its profile, turning an unknown id into a 400.

    Deliberately NOT falling back to the default topic: a typo'd topic would
    otherwise file fire footage into the fall-detection dataset and report
    success while doing it.
    """
    try:
        return ai_studio.get_profile(topic_id)
    except ai_studio.UnknownTopicError as e:
        raise HTTPException(status_code=400, detail=str(e))


class QueueAddRequest(pydantic.BaseModel):
    videoUrl: str
    title: str = ""
    topicId: str = ai_studio.DEFAULT_TOPIC_ID
    priority: int = 0


class ReviewItem(pydantic.BaseModel):
    frameId: str
    label: str


class ReviewRequest(pydantic.BaseModel):
    reviews: list[ReviewItem]
    topicId: str = ai_studio.DEFAULT_TOPIC_ID


class FrameSeedRequest(pydantic.BaseModel):
    """Ingestion hook for the local orchestrator's extracted frames (REQ-2)."""
    queueId: str
    topicId: str = ai_studio.DEFAULT_TOPIC_ID
    frames: list[dict] = []


@app.get("/ai-studio", response_class=HTMLResponse)
@app.get("/fall-studio", response_class=HTMLResponse)
async def ai_studio_page(request: Request, topic: str = ai_studio.DEFAULT_TOPIC_ID):
    profile = _resolve_topic(topic)
    creds = get_creds(request)
    logged_in = (creds is not None and creds.valid)
    return templates.TemplateResponse(
        request,
        "ai_studio.html",
        {
            "logged_in": logged_in,
            "profile": profile,
            "profiles": list(ai_studio.TOPIC_PROFILES.values()),
            "topic_id": profile["id"],
            "stats": ai_store.topic_stats(profile["id"]),
        },
    )


@app.get("/api/v1/ai-studio/topics")
@app.get("/api/v1/fall-studio/topics")
async def ai_studio_topics():
    return {
        "status": "ok",
        "defaultTopicId": ai_studio.DEFAULT_TOPIC_ID,
        "topics": list(ai_studio.TOPIC_PROFILES.values()),
    }


@app.post("/api/v1/ai-studio/queue")
@app.post("/api/v1/fall-studio/queue")
async def ai_studio_enqueue(body: QueueAddRequest):
    """Add one video to the training queue (REQ-1).

    The URL is parsed with the SAME extractor the player uses, so anything
    ytlite can play can be queued and nothing else can. A rejected URL returns
    400 rather than a row with status 'failed': a value we could never download
    is a request error, not a queue item.
    """
    profile = _resolve_topic(body.topicId)
    video_id = extract_youtube_video_id(body.videoUrl)
    if not video_id:
        raise HTTPException(
            status_code=400,
            detail=f"not a recognisable YouTube video URL: {body.videoUrl!r}",
        )
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    title = body.title.strip() or video_id
    row = ai_store.enqueue(profile["id"], canonical_url, title)
    return {
        "status": "queued",
        "id": row["id"],
        "videoId": video_id,
        "topicId": profile["id"],
        "title": row["title"],
    }


@app.get("/api/v1/ai-studio/queue")
@app.get("/api/v1/fall-studio/queue")
async def ai_studio_list_queue(
    topic: str | None = None, status: str | None = None, limit: int = 200
):
    if topic is not None:
        _resolve_topic(topic)
    try:
        return ai_store.list_queue(topic_id=topic, status=status, limit=limit)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/v1/ai-studio/frames")
@app.get("/api/v1/fall-studio/frames")
async def ai_studio_frames(
    topic: str | None = None,
    queueId: str | None = None,
    unreviewedOnly: bool = True,
    limit: int = 50,
):
    if topic is not None:
        _resolve_topic(topic)
    return ai_store.list_frames(
        topic_id=topic, queue_id=queueId, unreviewed_only=unreviewedOnly, limit=limit
    )


@app.post("/api/v1/ai-studio/frames")
@app.post("/api/v1/fall-studio/frames")
async def ai_studio_seed_frames(body: FrameSeedRequest):
    """Register candidate frames produced by the local extractor (REQ-2)."""
    profile = _resolve_topic(body.topicId)
    try:
        ids = ai_store.add_frames(body.queueId, profile["id"], body.frames)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=400, detail=f"frame missing field: {e}")
    return {"status": "ok" if ids else "empty", "created": len(ids), "ids": ids}


@app.post("/api/v1/ai-studio/review")
@app.post("/api/v1/fall-studio/review")
async def ai_studio_review(body: ReviewRequest):
    """Commit human labels from the keyboard review loop (REQ-3).

    Always 200 with a breakdown rather than 4xx on partial failure: the review
    UI submits batches, and one stale frame id must not discard the other
    forty-nine decisions the human just made. `rejected` / `unknown` carry the
    per-item reasons.
    """
    profile = _resolve_topic(body.topicId)
    result = ai_store.submit_reviews(
        profile["id"], [r.model_dump() for r in body.reviews]
    )
    result["stats"] = ai_store.topic_stats(profile["id"])
    return result


@app.get("/api/v1/ai-studio/stats")
@app.get("/api/v1/fall-studio/stats")
async def ai_studio_stats(topic: str = ai_studio.DEFAULT_TOPIC_ID):
    profile = _resolve_topic(topic)
    return {"status": "ok", **ai_store.topic_stats(profile["id"])}
