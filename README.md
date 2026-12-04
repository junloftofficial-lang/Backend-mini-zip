# FastAPI backend (alternative to the Cloudflare Worker)

Works with the existing `frontend/` unchanged: same `/api/download`, `/api/config`, `/health`, `/api/file`.

## Run locally
    cd backend-fastapi
    pip install -r requirements.txt
    python main.py            # http://localhost:8000/health  and  /docs
Put `window.API_BASE = "http://localhost:8000"` in `frontend/js/config.js` while testing.

## Deploy free (Render)
1. Push this project to GitHub. Render -> New -> Web Service (or Blueprint using `render.yaml`).
2. Root directory `backend-fastapi`, build `pip install -r requirements.txt`, start `uvicorn main:app --host 0.0.0.0 --port $PORT`.
3. Environment: `ALLOWED_ORIGINS` = your Pages URL, `SIGN_SECRET` = long random text, `PYTHON_VERSION` = 3.11.9.
4. Open `<render-url>/health`, then set that URL in `frontend/js/config.js` (`window.API_BASE`) and redeploy the frontend.
Free Render sleeps after inactivity (first request takes ~30-60 s) and downloads stream through it, so bandwidth is limited.

## Provider
Default: a keyless TikWM-style public endpoint (`TIKWM_BASE`). Its response (`play`, `wmplay`, `hdplay`, `cover`, `title`) matches your
data model; only `hdplay`/`play` are used, never `wmplay`. It is an unofficial third-party service and could not be tested live from here.
Or set `SOURCE_API_URL` (+ `SOURCE_API_KEY`) for a provider returning `{title, thumbnail, formats:[{height,url}]}`.

## Admin catalog
Your original `/videos/` CRUD and `/stats/` are kept but need header `X-Admin-Key: <ADMIN_KEY>` (disabled when `ADMIN_KEY` is empty), because anyone could otherwise write to them.

## Tests
`python test_core.py` (URL validation, signed links, SSRF guard, provider parsing, rate limit).
