"""HTTP routes for household appliances and the LG TV.

GET  /api/appliances                {"configured", "appliances": [...], "errors": {...}}
POST /api/appliances/{id}/{action}  start, stop, or temperature {"zone", "value"}
GET  /api/tv                        the TV: on, volume, what is showing, inputs, apps
POST /api/tv                        one command, see Tv.command
POST /api/setup/homeconnect | thinq | tv    from the setup page

They tell who is home and what runs, and switch things, so every app route needs the caller's gateway
access token, like the network routes. The setup routes are behind the PIN (see cube/server.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aiohttp import web

from bridge.appliances.model import ApplianceError
from bridge.network_api import _authorised, _json, preflight
from bridge.webos.service import TvError

if TYPE_CHECKING:
    from bridge.app import BridgeApp


def home_routes() -> list[web.RouteDef]:
    return [
        web.get("/api/appliances", api_appliances),
        web.post("/api/appliances/{id}/{action}", api_act),
        web.get("/api/tv", api_tv),
        web.post("/api/tv", api_tv_command),
        web.options("/api/appliances", preflight),
        web.options("/api/appliances/{id}/{action}", preflight),
        web.options("/api/tv", preflight),
        web.post("/api/setup/homeconnect", api_setup),
        web.post("/api/setup/thinq", api_setup),
        web.post("/api/setup/tv", api_setup),
    ]


async def _body(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except ValueError as exc:
        raise ValueError("expected JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    return body


def _appliances(bridge: BridgeApp) -> dict[str, Any]:
    makers = [m for m in (bridge.homeconnect, bridge.thinq) if m is not None]
    return {
        "configured": any(m.configured for m in makers),
        "appliances": [a.view() for m in makers for a in m.appliances()],
        "errors": {m.name: m.error for m in makers if m.configured and m.error},
    }


async def api_appliances(request: web.Request) -> web.Response:
    if (denied := await _authorised(request)) is not None:
        return denied
    return _json(_appliances(request.app["bridge"]))


async def api_act(request: web.Request) -> web.Response:
    bridge: BridgeApp = request.app["bridge"]
    if (denied := await _authorised(request)) is not None:
        return denied
    ident, action = request.match_info["id"], request.match_info["action"]
    maker = next((m for m in (bridge.homeconnect, bridge.thinq) if m is not None and any(a.id == ident for a in m.appliances())), None)
    if maker is None:
        return _json({"error": "no such appliance"}, 404)
    try:
        await maker.act(ident, action, await _body(request))
    except ValueError as exc:
        return _json({"error": str(exc)}, 400)
    except ApplianceError as exc:
        return _json({"error": str(exc)}, 409)
    return _json(_appliances(bridge))


async def api_tv(request: web.Request) -> web.Response:
    bridge: BridgeApp = request.app["bridge"]
    if (denied := await _authorised(request)) is not None:
        return denied
    return _json(bridge.tv.view() if bridge.tv is not None else {"configured": False})


async def api_tv_command(request: web.Request) -> web.Response:
    bridge: BridgeApp = request.app["bridge"]
    if (denied := await _authorised(request)) is not None:
        return denied
    if bridge.tv is None or not bridge.tv.configured:
        return _json({"error": "no TV is set up on the bridge"}, 409)
    try:
        await bridge.tv.command(await _body(request))
    except ValueError as exc:
        return _json({"error": str(exc)}, 400)
    except TvError as exc:
        return _json({"error": str(exc)}, 409)
    return _json(bridge.tv.view())


async def api_setup(request: web.Request) -> web.Response:
    bridge: BridgeApp = request.app["bridge"]
    service = getattr(bridge, request.path.rsplit("/", 1)[-1])
    if service is None:
        return web.json_response({"ok": False, "error": "this part of the bridge did not start; see its log"}, status=503)
    try:
        message = await service.setup(await _body(request))
    except (ValueError, ApplianceError) as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, "message": message})
