"""Butter in the browser: its web build plus a forward to the gateway, on a port of its own.

The gateway's Open API sends no CORS headers, so a web page can only call it from its own origin.
This app serves Butter's exported web build and forwards `/open-api/...` to the gateway (the event
stream included), so the page and the API share one origin. Butter's calls to the bridge's own
`/api/...` routes go to the main port, which answers them with CORS headers already.

`/odp/...` is a fixed forward to HungaroMet's open data portal, which sends no CORS headers either.

Pairing (`/butter/pair`): the gateway only shows its "Allow" dialog while token requests keep arriving,
and phone browsers pause a page as soon as you switch to the hub console in another tab. So the bridge
asks the gateway on the page's behalf, and the page collects the token when it comes back.

The build itself comes from a GitHub release of Butter (a zip of `expo export --platform web`). The
bridge fetches it at start and every few hours, and keeps it under `<data dir>/butter-web`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import aiohttp
from aiohttp import web

from bridge.config import ButterConfig

log = logging.getLogger(__name__)

# Request headers passed to the gateway; everything else (cookies, origin, ...) stays here.
FORWARD_REQUEST_HEADERS = ("Authorization", "Content-Type", "Accept", "Last-Event-ID")
FORWARD_RESPONSE_HEADERS = ("Content-Type", "Cache-Control")
ODP_ORIGIN = "https://odp.met.hu"
ODP_PREFIX = "climate/observations_hungary/"
# Hashed file names: safe to keep forever.
IMMUTABLE_PREFIXES = ("_expo/static/", "assets/")

MISSING_HTML = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Butter</title><body style="font-family:system-ui;padding:2rem;max-width:32rem">
<h1>Butter isn't here yet</h1><p>The bridge hasn't downloaded Butter's web build yet. It tries at
start and every few hours; check the bridge's log, then reload this page.</p></body>"""


def make_butter_app(cube_host: str, web_dir: Path) -> web.Application:
    app = web.Application()
    app["cube_base"] = f"http://{cube_host}"
    app["web_dir"] = web_dir
    app["pairings"] = {}
    app.cleanup_ctx.append(_client_session)
    app.add_routes(
        [
            web.post("/butter/pair", pair_start),
            web.get("/butter/pair/{id}", pair_status),
            web.delete("/butter/pair/{id}", pair_cancel),
            web.route("*", "/open-api/{tail:.*}", forward_gateway),
            web.get("/odp/{tail:.*}", forward_odp),
            web.get("/{path:.*}", serve_static),
        ]
    )
    return app


async def _client_session(app: web.Application):  # noqa: ANN201
    # No total timeout: the event stream stays open for as long as the page does.
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
    async with aiohttp.ClientSession(timeout=timeout, auto_decompress=False) as session:
        app["session"] = session
        yield
        for pairing in app["pairings"].values():
            pairing.task.cancel()


# ----- pairing -------------------------------------------------------------------------------

PAIR_SECONDS = 300
PAIR_INTERVAL = 2
PAIR_KEEP = 600  # forget a pairing this long after it started, collected or not
MAX_PAIRINGS = 4


@dataclass
class Pairing:
    started: float
    task: asyncio.Task
    state: str = "waiting"  # waiting | done | failed
    token: str | None = None
    error: str | None = None


async def pair_start(request: web.Request) -> web.Response:
    pairings: dict[str, Pairing] = request.app["pairings"]
    now = time.monotonic()
    for key in [k for k, p in pairings.items() if now - p.started > PAIR_KEEP]:
        pairings.pop(key).task.cancel()
    if sum(p.state == "waiting" for p in pairings.values()) >= MAX_PAIRINGS:
        return web.json_response({"error": "too many pairings waiting; try again in a few minutes"}, status=429)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    app_name = str(body.get("app_name") or "Butter")[:40]
    pid = secrets.token_urlsafe(12)
    pairing = Pairing(started=now, task=asyncio.create_task(_wait_for_allow(request.app, pid, app_name)))
    pairings[pid] = pairing
    return web.json_response({"id": pid, "seconds": PAIR_SECONDS})


async def pair_status(request: web.Request) -> web.Response:
    pairings: dict[str, Pairing] = request.app["pairings"]
    pid = request.match_info["id"]
    pairing = pairings.get(pid)
    if pairing is None:
        return web.json_response({"state": "failed", "error": "no such pairing (it may have expired)"}, status=404)
    elapsed = int(time.monotonic() - pairing.started)
    if pairing.state == "done":
        pairings.pop(pid, None)  # the token goes out once
        return web.json_response({"state": "done", "token": pairing.token})
    return web.json_response({"state": pairing.state, "error": pairing.error, "elapsed": elapsed})


async def pair_cancel(request: web.Request) -> web.Response:
    pairing = request.app["pairings"].pop(request.match_info["id"], None)
    if pairing is not None:
        pairing.task.cancel()
    return web.json_response({"ok": True})


async def _wait_for_allow(app: web.Application, pid: str, app_name: str) -> None:
    session: aiohttp.ClientSession = app["session"]
    url = f"{app['cube_base']}/open-api/v2/rest/bridge/access_token"
    deadline = time.monotonic() + PAIR_SECONDS
    pairing: Pairing | None = None
    while time.monotonic() < deadline:
        pairing = app["pairings"].get(pid)
        if pairing is None:
            return
        try:
            # This session leaves bodies compressed (it relays them as-is), so ask for a plain one.
            async with session.get(url, params={"app_name": app_name}, headers={"Accept-Encoding": "identity"}, timeout=aiohttp.ClientTimeout(total=8)) as res:
                body = json.loads(await res.read())
            token = (body.get("data") or {}).get("token") if body.get("error") == 0 else None
            if token:
                pairing.state, pairing.token = "done", token
                log.info("Butter web: paired %r with the gateway", app_name)
                return
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.debug("pairing: token request failed: %s", exc)
        await asyncio.sleep(PAIR_INTERVAL)
    pairing = app["pairings"].get(pid)
    if pairing is not None:
        pairing.state, pairing.error = "failed", "timed out waiting for Allow on the hub"


# ----- forwards ------------------------------------------------------------------------------


async def forward_gateway(request: web.Request) -> web.StreamResponse:
    url = f"{request.app['cube_base']}/open-api/{request.match_info['tail']}"
    headers = {k: v for k in FORWARD_REQUEST_HEADERS if (v := request.headers.get(k))}
    body = await request.read() if request.can_read_body else None
    return await _relay(request, request.method, url, headers, body)


async def forward_odp(request: web.Request) -> web.StreamResponse:
    tail = request.match_info["tail"]
    if not tail.startswith(ODP_PREFIX) or ".." in PurePosixPath(tail).parts:
        raise web.HTTPNotFound()
    return await _relay(request, "GET", f"{ODP_ORIGIN}/{tail}", {}, None)


async def _relay(request: web.Request, method: str, url: str, headers: dict[str, str], body: bytes | None) -> web.StreamResponse:
    session: aiohttp.ClientSession = request.app["session"]
    try:
        upstream = await session.request(method, url, params=request.query, headers=headers, data=body, allow_redirects=False)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        log.debug("forward to %s failed: %s", url, exc)
        return web.json_response({"error": 502, "message": f"bridge could not reach {url.split('/')[2]}: {exc}"}, status=502)
    async with upstream:
        response = web.StreamResponse(status=upstream.status)
        for name in FORWARD_RESPONSE_HEADERS:
            if name in upstream.headers:
                response.headers[name] = upstream.headers[name]
        if "Content-Encoding" in upstream.headers:
            response.headers["Content-Encoding"] = upstream.headers["Content-Encoding"]
        if upstream.headers.get("Content-Type", "").startswith("text/event-stream"):
            response.headers["Cache-Control"] = "no-cache"
            response.headers["X-Accel-Buffering"] = "no"
        await response.prepare(request)
        try:
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
        except (ConnectionResetError, aiohttp.ClientError, asyncio.CancelledError):
            # The page went away (or the gateway did); either way this stream is over.
            pass
        return response


# ----- the web build ---------------------------------------------------------------------------


async def serve_static(request: web.Request) -> web.StreamResponse:
    web_dir: Path = request.app["web_dir"]
    if not (web_dir / "index.html").is_file():
        return web.Response(text=MISSING_HTML, content_type="text/html", status=503)
    rel = request.match_info["path"].strip("/")
    file = resolve(web_dir, rel)
    if file is None:
        file = web_dir / "+not-found.html"
    immutable = rel.startswith(IMMUTABLE_PREFIXES)
    cache = "public, max-age=31536000, immutable" if immutable else "no-cache"
    # FileResponse sends a precompressed `.gz` / `.br` sibling when the browser accepts it.
    return web.FileResponse(file, headers={"Cache-Control": cache})


def resolve(web_dir: Path, rel: str) -> Path | None:
    """Map a URL path to a file of Expo's static export: `x`, `x.html`, `x/index.html`, or a `[param]` route."""
    parts = [p for p in rel.split("/") if p]
    if any(p in (".", "..") or p.startswith(".") for p in parts):
        return None
    root = web_dir.resolve()
    here = root
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if last:
            for candidate in (here / part, here / f"{part}.html", here / part / "index.html"):
                if candidate.is_file():
                    return _inside(root, candidate)
            dynamic = _dynamic(here, as_file=True)
            return _inside(root, dynamic) if dynamic else None
        if (here / part).is_dir():
            here = here / part
            continue
        dynamic = _dynamic(here, as_file=False)
        if dynamic is None:
            return None
        here = dynamic
    return _inside(root, here / "index.html") if (here / "index.html").is_file() else None


def _dynamic(directory: Path, as_file: bool) -> Path | None:
    """A `[param]` segment in this directory (route groups like `(tabs)` are not URL segments)."""
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return None
    for entry in entries:
        name = entry.name
        if as_file and entry.is_file() and name.startswith("[") and name.endswith("].html") and not name.startswith("[..."):
            return entry
        if not as_file and entry.is_dir() and name.startswith("[") and name.endswith("]"):
            return entry
    return None


def _inside(root: Path, path: Path) -> Path | None:
    resolved = path.resolve()
    return resolved if resolved.is_relative_to(root) else None


# ----- fetching the build ----------------------------------------------------------------------


class WebBuildUpdater:
    """Keeps `<data dir>/butter-web` at the latest web build published in Butter's GitHub release."""

    def __init__(self, cfg: ButterConfig, web_dir: Path, state_file: Path) -> None:
        self.cfg = cfg
        self.web_dir = web_dir
        self.state_file = state_file

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.check()
            except Exception as exc:  # noqa: BLE001
                log.warning("Butter web build: update check failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), self.cfg.update_hours * 3600)
            except asyncio.TimeoutError:
                pass

    async def check(self) -> bool:
        """Download the release asset when it changed since the last download. True if it was installed."""
        api = f"https://api.github.com/repos/{self.cfg.repo}/releases/tags/{self.cfg.tag}"
        timeout = aiohttp.ClientTimeout(total=300)
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "ihost-bridge"}) as session:
            async with session.get(api, headers={"Accept": "application/vnd.github+json"}) as res:
                if res.status == 404:
                    log.info("Butter web build: no release %r in %s yet", self.cfg.tag, self.cfg.repo)
                    return False
                res.raise_for_status()
                release = await res.json()
            asset = next((a for a in release.get("assets", []) if a.get("name") == self.cfg.asset), None)
            if asset is None:
                log.info("Butter web build: release %r has no %s", self.cfg.tag, self.cfg.asset)
                return False
            stamp = f"{asset.get('id')}:{asset.get('updated_at')}"
            if stamp == self._installed() and (self.web_dir / "index.html").is_file():
                return False
            log.info("Butter web build: downloading %s (%s bytes)", self.cfg.asset, asset.get("size"))
            async with session.get(asset["browser_download_url"]) as res:
                res.raise_for_status()
                data = await res.read()
        await asyncio.to_thread(self._install, data)
        self.state_file.write_text(json.dumps({"installed": stamp}))
        log.info("Butter web build: installed %s", stamp)
        return True

    def _installed(self) -> str | None:
        try:
            return json.loads(self.state_file.read_text()).get("installed")
        except (OSError, ValueError):
            return None

    def _install(self, data: bytes) -> None:
        parent = self.web_dir.parent
        parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".butter-web-", dir=parent))
        try:
            with tempfile.TemporaryFile() as tmp:
                tmp.write(data)
                tmp.seek(0)
                with zipfile.ZipFile(tmp) as archive:
                    root = staging.resolve()
                    for member in archive.infolist():
                        target = (staging / member.filename).resolve()
                        if not target.is_relative_to(root):
                            raise ValueError(f"unsafe path in archive: {member.filename}")
                    archive.extractall(staging)
            if not (staging / "index.html").is_file():
                raise ValueError("archive has no index.html at its root")
            old = parent / f".{self.web_dir.name}-old"
            shutil.rmtree(old, ignore_errors=True)
            if self.web_dir.exists():
                self.web_dir.rename(old)
            staging.rename(self.web_dir)
            shutil.rmtree(old, ignore_errors=True)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
