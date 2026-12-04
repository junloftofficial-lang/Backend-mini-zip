"""TikTok Downloader API (FastAPI).

Endpoints used by the website:
  GET  /health        status check (open it in the browser)
  GET  /api/config    ad settings
  POST /api/download  {"url": "https://www.tiktok.com/@user/video/123"} -> {title, thumbnail, formats}
  GET  /api/file?t=   signed download proxy (makes the browser really save the MP4)
Admin-only video catalog (your original CRUD, protected by the X-Admin-Key header):
  /videos/, /videos/{aweme_id}, /stats/
"""
import hmac
import os
import secrets
import time
from typing import Optional

import requests
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

import core

app = FastAPI(title="TikTok Video Data API",
              description="Backend for the TikTok downloader website", version="2.0.0")

# ---------------- settings (environment variables) ----------------
ORIGINS = [o.strip().rstrip("/") for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
if any("YOUR-SITE" in o for o in ORIGINS):
    ORIGINS = ["*"]  # placeholder not replaced yet: stay usable while testing
SIGN_SECRET = os.getenv("SIGN_SECRET") or secrets.token_urlsafe(32)  # random fallback: set it so links survive restarts
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
SOURCE_API_URL = os.getenv("SOURCE_API_URL", "").strip()   # optional custom provider (generic JSON shape)
SOURCE_API_KEY = os.getenv("SOURCE_API_KEY", "")
TIKWM_BASE = os.getenv("TIKWM_BASE", "https://www.tikwm.com").rstrip("/")
PER_MINUTE = int(os.getenv("RATE_PER_MINUTE", "6"))

app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "POST", "OPTIONS"],
                   allow_headers=["Content-Type"], allow_credentials=False)

download_limiter = core.RateLimiter(PER_MINUTE, 60)
file_limiter = core.RateLimiter(PER_MINUTE * 5, 60)
CACHE, CACHE_TTL = {}, 600  # normalized results by link; the cached links are signed per request


def client_ip(request: Request):
    # Behind Render/Cloudflare the right-most X-Forwarded-For entry is added by the trusted proxy.
    xff = request.headers.get("x-forwarded-for", "")
    return xff.split(",")[-1].strip() if xff else (request.client.host if request.client else "?")


def err(code, message, status):
    return JSONResponse({"error": code, "message": message}, status_code=status)


@app.exception_handler(RequestValidationError)
async def bad_request(_, __):
    return err("invalid_url", "Please enter a valid TikTok video link.", 400)


# ---------------- website endpoints ----------------
@app.get("/")
def root():
    return {"status": "online", "message": "TikTok Downloader API", "documentation": "/docs"}


@app.get("/health")
def health():
    return {"status": "ok", "service": "tiktok-downloader-fastapi",
            "origin_configured": ORIGINS != ["*"],
            "provider": "custom" if SOURCE_API_URL else "tikwm",
            "sign_secret_set": bool(os.getenv("SIGN_SECRET"))}


@app.get("/api/config")
def public_config():
    mode = os.getenv("ADS_MODE", "placeholder").lower()
    client = core.clean(os.getenv("ADSENSE_CLIENT"), r"ca-pub-\d{16}")
    names = {"top": "TOP", "result": "RESULT", "mid": "MID", "bottom": "BOTTOM"}
    slots = {k: core.clean(os.getenv("ADSENSE_SLOT_" + v), r"\d{6,12}") for k, v in names.items()}
    if mode not in ("off", "placeholder", "live") or (mode == "live" and not (client and any(slots.values()))):
        mode = "placeholder"
    return JSONResponse({"ads": {"mode": mode, "client": client, "slots": slots}},
                        headers={"Cache-Control": "public, max-age=300"})


class DownloadRequest(BaseModel):
    url: str = Field(max_length=300)


def fetch_info(video_url):
    """Ask the provider and return {title, thumbnail, formats}. Raises core.NoFiles / requests errors."""
    if SOURCE_API_URL:
        if not SOURCE_API_URL.startswith("https://"):
            raise requests.RequestException("SOURCE_API_URL must use https")
        headers = {"Authorization": "Bearer " + SOURCE_API_KEY} if SOURCE_API_KEY else {}
        r = requests.get(SOURCE_API_URL, params={"url": video_url}, headers=headers,
                         timeout=15, allow_redirects=False)
        r.raise_for_status()
        return core.normalize_generic(r.json())
    for attempt in (1, 2):
        r = requests.get(TIKWM_BASE + "/api/", params={"url": video_url, "hd": 1},
                         headers={"Accept": "application/json"}, timeout=15, allow_redirects=False)
        r.raise_for_status()
        body = r.json()
        if isinstance(body, dict) and body.get("code") != 0 and attempt == 1 and "limit" in str(body.get("msg", "")).lower():
            time.sleep(1.2)  # free public endpoints allow ~1 request/second
            continue
        return core.normalize_tikwm(body, TIKWM_BASE)


@app.post("/api/download")
def download(body: DownloadRequest, request: Request):
    if not download_limiter.allow(client_ip(request)):
        return err("rate_limited", "Too many requests. Please try again in a minute.", 429)
    url = core.validate_url(body.url)
    if not url:
        return err("invalid_url", "Please enter a valid TikTok video link.", 400)
    hit = CACHE.get(url)
    if hit and time.time() - hit[0] < CACHE_TTL:
        info = hit[1]
    else:
        try:
            info = fetch_info(url)
        except core.NoFiles as e:
            if str(e) == "photo":
                return err("photo_post", "This link is a photo slideshow, not a video.", 422)
            return err("source_error", "No watermark-free file was available for this video "
                       "(it may be private, removed or region-blocked).", 502)
        except (requests.RequestException, ValueError):
            return err("source_error", "The video source could not be reached. Please try again later.", 502)
        if len(CACHE) > 300:
            CACHE.clear()
        CACHE[url] = (time.time(), info)
    out = {"title": info["title"], "thumbnail": info["thumbnail"],
           "formats": [dict(f, url="{}/api/file?t={}".format(str(request.base_url).rstrip("/"),
                                                            core.sign_url(SIGN_SECRET, f["url"])))
                       for f in info["formats"]]}
    return out


@app.get("/api/file")
def file_proxy(request: Request, t: str = Query(max_length=2000)):
    if not file_limiter.allow(client_ip(request)):
        return err("rate_limited", "Too many requests. Please try again in a minute.", 429)
    target = core.verify_token(SIGN_SECRET, t)
    if not target:
        return err("bad_token", "This download link has expired. Please paste the video link again.", 403)
    try:
        for _ in range(4):  # follow a few CDN redirects, re-checking every hop
            if not core.is_public_https(target):
                return err("bad_target", "Blocked file address.", 400)
            up = requests.get(target, stream=True, timeout=(5, 30), allow_redirects=False,
                              headers={"User-Agent": "Mozilla/5.0", "Referer": TIKWM_BASE + "/"})
            if up.is_redirect and up.headers.get("location"):
                target = requests.compat.urljoin(target, up.headers["location"])
                up.close()
                continue
            break
        else:
            return err("source_error", "Too many redirects.", 502)
        if up.status_code != 200:
            up.close()
            return err("source_error", "The file could not be fetched (HTTP {}).".format(up.status_code), 502)
    except requests.RequestException:
        return err("source_error", "The file could not be fetched.", 502)
    headers = {"Content-Disposition": 'attachment; filename="tiktok-video.mp4"', "Cache-Control": "no-store"}
    if up.headers.get("content-length"):
        headers["Content-Length"] = up.headers["content-length"]
    return StreamingResponse(up.iter_content(64 * 1024), media_type="video/mp4", headers=headers,
                             background=None)


# ---------------- admin-only video catalog (your original data models) ----------------
class Author(BaseModel):
    unique_id: str
    nickname: str
    avatar: str


class TikTokVideo(BaseModel):
    aweme_id: str
    region: str
    title: str
    cover: str
    origin_cover: str
    play: str
    wmplay: str
    music: str
    play_count: int
    digg_count: int
    comment_count: int
    create_time: int
    author: Author


class APIResponse(BaseModel):
    code: int
    msg: str
    data: Optional[TikTokVideo] = None


videos_database = {}  # in memory: cleared when the server restarts (free hosting sleeps often)


def require_admin(x_admin_key: str = Header(default="")):
    if not ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Admin endpoints are disabled (set ADMIN_KEY).")
    if not hmac.compare_digest(x_admin_key.encode(), ADMIN_KEY.encode()):
        raise HTTPException(status_code=401, detail="Invalid admin key.")


@app.post("/videos/", response_model=APIResponse, dependencies=[Depends(require_admin)])
def create_video(video: TikTokVideo):
    if video.aweme_id in videos_database:
        raise HTTPException(status_code=400, detail="Video ID already exists")
    videos_database[video.aweme_id] = video
    return {"code": 0, "msg": "success", "data": video}


@app.get("/videos/", response_model=list[TikTokVideo], dependencies=[Depends(require_admin)])
def get_all_videos():
    return list(videos_database.values())


@app.get("/videos/{aweme_id}", response_model=APIResponse, dependencies=[Depends(require_admin)])
def get_video_by_id(aweme_id: str):
    if aweme_id not in videos_database:
        raise HTTPException(status_code=404, detail="Video not found")
    return {"code": 0, "msg": "success", "data": videos_database[aweme_id]}


@app.put("/videos/{aweme_id}", response_model=APIResponse, dependencies=[Depends(require_admin)])
def update_video(aweme_id: str, video: TikTokVideo):
    if aweme_id not in videos_database:
        raise HTTPException(status_code=404, detail="Video not found")
    videos_database[aweme_id] = video
    return {"code": 0, "msg": "success", "data": video}


@app.delete("/videos/{aweme_id}", dependencies=[Depends(require_admin)])
def delete_video(aweme_id: str):
    if aweme_id not in videos_database:
        raise HTTPException(status_code=404, detail="Video not found")
    del videos_database[aweme_id]
    return {"code": 0, "msg": "success", "data": None}


@app.get("/stats/", dependencies=[Depends(require_admin)])
def get_statistics():
    vs = list(videos_database.values())
    return {"total_videos": len(vs), "total_views": sum(v.play_count for v in vs),
            "total_likes": sum(v.digg_count for v in vs)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
