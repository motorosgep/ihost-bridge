"""LG ThinQ Connect: fridge, WashTower, washer and dryer over LG's official cloud API.

LG's own Python SDK (`thinqconnect`, Apache-2.0) needs `awscrt` for push messages, which has no build for
the iHost's 32-bit ARM. The API itself is plain HTTPS, so this talks to it directly and asks for the state
every so often: once a minute while a machine runs, less when idle. Endpoints, headers and the public API
key follow the SDK, version 1.0.15.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp

from bridge.appliances.model import Appliance, ApplianceError, Kind, State, Temperature, steady_end, words
from bridge.core.settings import read_settings, write_settings

log = logging.getLogger(__name__)

API_KEY = "v6GFvkweNo7DK7yD3ylIZ9w52aKBU0eJ7wLXkSR3"  # the SDK's, the same for every user; the access token is what identifies one
ASIA = set("AU BD CN HK ID IN JP KH KR LA LK MM MY NP NZ PH SG TH TW VN".split())
AMERICAS = set("AG AR AW BB BO BR BS BZ CA CL CO CR CU DM DO EC GD GT GY HN HT JM KN LC MX NI PA PE PR PY SR SV TT US UY VC VE".split())
KINDS: dict[str, Kind] = {
    "DEVICE_REFRIGERATOR": "fridge", "DEVICE_WASHER": "washer", "DEVICE_WASHTOWER_WASHER": "washer",
    "DEVICE_DRYER": "dryer", "DEVICE_WASHTOWER_DRYER": "dryer",
}
TOWER = "DEVICE_WASHTOWER"  # one device holding a washer and a dryer
STATES: dict[str, State] = {
    "POWER_OFF": "off", "SLEEP": "off", "INITIAL": "ready", "RESERVED": "scheduled", "PAUSE": "paused",
    "END": "finished", "ERROR": "error",
}
ACTIONS = {"start": "START", "stop": "STOP"}
TIMEOUT = aiohttp.ClientTimeout(total=20)
BUSY_EVERY, IDLE_EVERY, FRIDGE_EVERY, LIST_EVERY = 60, 180, 300, 6 * 3600
BACKOFF = 1800
LIMIT_CODES = {"1306"}
TOKEN_CODES = {"1103", "1218", "1302", "1303", "1301"}
OFFLINE_CODES = {"1222"}


class ThinqError(ApplianceError):
    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


def region(country: str) -> str:
    return "kic" if country in ASIA else "aic" if country in AMERICAS else "eic"


def section(data: Any, name: str) -> dict[str, Any]:
    """A block of a state or profile; some models wrap it in a one-item list."""
    value = data.get(name) if isinstance(data, dict) else None
    if isinstance(value, list):
        value = value[0] if value else None
    return value if isinstance(value, dict) else {}


class Part:
    """One appliance as shown: a whole device, or one half of a WashTower."""

    def __init__(self, device: dict[str, Any], kind: Kind, half: str | None) -> None:
        info = device.get("deviceInfo") or {}
        self.device_id = str(device["deviceId"])
        self.kind = kind
        self.half = half
        self.id = f"{self.device_id}:{half}" if half else self.device_id
        alias = str(info.get("alias") or "LG appliance")
        self.name = f"{alias} {half}" if half else alias
        self.model = str(info.get("modelName") or "")
        self.profile: dict[str, Any] = {}
        self.state: dict[str, Any] = {}
        self.located = False  # state arrived as a list by location, so commands must name one
        self.online = False
        self.updated = time.time()
        self._ends_at: float | None = None

    def take_profile(self, profile: dict[str, Any]) -> None:
        body = section(profile, self.half) if self.half else profile
        prop = body.get("property")
        self.profile = (prop[0] if isinstance(prop, list) and prop else prop) or {}

    def take_state(self, state: Any) -> None:
        body = state.get(self.half) if self.half and isinstance(state, dict) else state
        self.located = isinstance(body, list)
        if isinstance(body, list):
            body = next((b for b in body if section(b, "location").get("locationName") in (None, "MAIN")), body[0] if body else {})
        self.state = body if isinstance(body, dict) else {}
        self.online, self.updated = True, time.time()
        timer = section(self.state, "timer")
        seconds = (int(timer.get("remainHour") or 0) * 60 + int(timer.get("remainMinute") or 0)) * 60
        self._ends_at = steady_end(self._ends_at, seconds, self.updated) if self.run_state in ("running", "paused") else None

    @property
    def raw_state(self) -> str:
        return str(section(self.state, "runState").get("currentState") or "")

    @property
    def run_state(self) -> State:
        if self.kind == "fridge":
            return "running"
        raw = self.raw_state
        return STATES.get(raw, "running") if raw else "unknown"

    @property
    def operation_key(self) -> str:
        return "washerOperationMode" if self.kind == "washer" else "dryerOperationMode"

    def _operations(self) -> list[str]:
        mode = section(self.profile, "operation").get(self.operation_key)
        values = ((mode or {}).get("value") or {}).get("w") if isinstance(mode, dict) else None
        return values if isinstance(values, list) else []

    def temperatures(self) -> list[Temperature]:
        zones = self.state.get("temperatureInUnits") or self.state.get("temperature") or []
        limits = {z.get("locationName"): z for z in self.profile.get("temperatureInUnits") or [] if isinstance(z, dict)}
        out = []
        for zone in zones if isinstance(zones, list) else []:
            where = str(zone.get("locationName") or "")
            target = zone.get("targetTemperatureC", zone.get("targetTemperature") if zone.get("unit") == "C" else None)
            if not where or not isinstance(target, (int, float)):
                continue
            spec = (limits.get(where) or {}).get("targetTemperatureC")
            span = ((spec.get("value") or {}).get("w") if isinstance(spec, dict) and "w" in (spec.get("mode") or []) else None) or {}
            out.append(Temperature(where.lower(), target, span.get("min"), span.get("max"), span.get("step") or 1))
        return out

    def view(self) -> Appliance:
        state = self.run_state if self.online else "unknown"
        doors = self.state.get("doorStatus") or []
        is_open = [d.get("doorState") == "OPEN" for d in doors if isinstance(d, dict) and d.get("doorState")] if isinstance(doors, list) else []
        remote = section(self.state, "remoteControlEnable").get("remoteControlEnabled") is True
        actions = []
        if self.online and remote and self.kind in ("washer", "dryer"):
            for action, modes in (("start", ("ready", "paused", "finished")), ("stop", ("running",))):
                if state in modes and ACTIONS[action] in self._operations():
                    actions.append(action)
        phase = words(self.raw_state) if state == "running" and self.kind != "fridge" and self.raw_state != "RUNNING" else None
        timer = section(self.state, "timer")
        total = (int(timer.get("totalHour") or 0) * 60 + int(timer.get("totalMinute") or 0)) * 60
        progress = None
        if self._ends_at and total:
            progress = max(0, min(100, round(100 * (1 - (self._ends_at - time.time()) / total))))
        return Appliance(
            id=self.id, source="thinq", kind=self.kind, name=self.name, brand="LG", model=self.model, online=self.online,
            state=state, phase=phase, ends_at=self._ends_at, progress=progress,
            door=("open" if any(is_open) else "closed") if is_open else None,
            temperatures=self.temperatures() if self.kind == "fridge" else [], actions=actions, updated=self.updated,
        )


class Thinq:
    """Polls LG's cloud and passes commands on."""

    name = "thinq"

    def __init__(self, session: aiohttp.ClientSession, data_dir: Path, base: str | None = None) -> None:
        self.session = session
        self.base = base
        self.file = data_dir / "thinq.json"
        self.settings = read_settings(self.file)
        self.parts: dict[str, Part] = {}
        self.error: str | None = None
        self._due: dict[str, float] = {}
        self._list_due = 0.0
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.settings.get("token"))

    def appliances(self) -> list[Appliance]:
        return [p.view() for p in self.parts.values()]

    def status(self) -> dict[str, Any]:
        """For the setup page. Never includes the access token."""
        return {"configured": self.configured, "country": self.settings.get("country"), "appliances": [p.name for p in self.parts.values()], "error": self.error}

    async def setup(self, body: dict[str, Any]) -> str:
        token = str(body.get("token") or "").strip()
        country = str(body.get("country") or "").strip().upper()
        if body.get("off"):
            async with self._lock:
                self.settings, self.error = {}, None
                self.parts.clear()
                self.file.unlink(missing_ok=True)
            return "LG ThinQ switched off"
        token = token or str(self.settings.get("token") or "")
        if not token:
            raise ValueError("paste the personal access token from connect-pat.lgthinq.com")
        if not re.fullmatch(r"[A-Z]{2}", country):
            raise ValueError("the country is two letters, such as HU")
        async with self._lock:
            previous = self.settings
            self.settings = {"token": token, "country": country, "client_id": previous.get("client_id") or str(uuid.uuid4())}
            try:
                await self._list()
            except ApplianceError as exc:
                self.settings = previous  # a typing mistake must not cost a token that works
                raise ValueError(str(exc)) from exc
            write_settings(self.file, self.settings)
            self.error = None
        self._wake.set()
        return "connected: " + (", ".join(p.name for p in self.parts.values()) or "no fridge, washer or dryer in this account")

    async def _call(self, method: str, path: str, body: Any = None) -> Any:
        country = self.settings["country"]
        headers = {
            "Authorization": f"Bearer {self.settings['token']}", "x-country": country, "x-client-id": self.settings["client_id"],
            "x-message-id": base64.urlsafe_b64encode(uuid.uuid4().bytes)[:-2].decode(), "x-api-key": API_KEY, "x-service-phase": "OP",
        }
        if method == "POST":
            headers["x-conditional-control"] = "true"
        url = f"{self.base or f'https://api-{region(country)}.lgthinq.com'}/{path}"
        try:
            async with self.session.request(method, url, headers=headers, json=body, timeout=TIMEOUT) as res:
                reply = await res.json(content_type=None)
                if res.ok:
                    return reply.get("response")
                error = reply.get("error") or {}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError) as exc:
            raise ApplianceError(f"LG did not answer: {exc or type(exc).__name__}") from exc
        code = str(error.get("code") or res.status)
        text = "LG does not accept the access token" if code in TOKEN_CODES else "LG's request limit is reached" if code in LIMIT_CODES else str(error.get("message") or f"LG answered {code}")
        raise ThinqError(code, text)

    # ----- keeping current -----------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self._wake.clear()
            wait: float = 15
            if self.configured:
                try:
                    async with self._lock:
                        await self.tick()
                    self.error = None
                except ApplianceError as exc:
                    self.error = str(exc)
                    wait = BACKOFF if isinstance(exc, ThinqError) and exc.code in LIMIT_CODES | TOKEN_CODES else 120
                    log.warning("LG ThinQ: %s; next try in %d s", exc, wait)
            try:
                await asyncio.wait_for(self._wake.wait(), wait)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> None:
        now = time.monotonic()
        if now >= self._list_due or not self._list_due:
            await self._list()
        for device_id in {p.device_id for p in self.parts.values()}:
            if now >= self._due.get(device_id, 0):
                await self._read(device_id)

    async def _list(self) -> None:
        devices = await self._call("GET", "devices") or []
        parts: dict[str, Part] = {}
        for device in devices:
            kind = str((device.get("deviceInfo") or {}).get("deviceType"))
            made = [Part(device, "washer", "washer"), Part(device, "dryer", "dryer")] if kind == TOWER else [Part(device, KINDS[kind], None)] if kind in KINDS else []
            for part in made:
                old = self.parts.get(part.id)
                if old is not None:
                    old.name = part.name
                parts[part.id] = old or part
        for device_id in {p.device_id for p in parts.values() if not p.profile}:
            profile = await self._call("GET", f"devices/{device_id}/profile") or {}
            for part in parts.values():
                if part.device_id == device_id:
                    part.take_profile(profile)
        self.parts = parts
        self._list_due = time.monotonic() + LIST_EVERY

    async def _read(self, device_id: str) -> None:
        mine = [p for p in self.parts.values() if p.device_id == device_id]
        try:
            state = await self._call("GET", f"devices/{device_id}/state")
            for part in mine:
                part.take_state(state or {})
        except ThinqError as exc:
            if exc.code not in OFFLINE_CODES:
                raise
            for part in mine:
                part.online = False
        every = FRIDGE_EVERY if all(p.kind == "fridge" for p in mine) else BUSY_EVERY if any(p.online and p.run_state in ("running", "paused") for p in mine) else IDLE_EVERY
        self._due[device_id] = time.monotonic() + every

    # ----- commands --------------------------------------------------------------------

    async def act(self, part_id: str, action: str, body: dict[str, Any]) -> None:
        part = self.parts.get(part_id)
        if part is None:
            raise LookupError("no such appliance")
        if action == "temperature":
            payload = self._temperature(part, body)
        elif action in part.view().actions:
            payload = {"operation": {part.operation_key: ACTIONS[action]}}
            if part.half:
                payload = {part.half: payload}
            elif part.located:
                payload = {"location": {"locationName": "MAIN"}, **payload}
        else:
            raise ApplianceError("it cannot do that right now; remote control must be switched on at the machine")
        await self._call("POST", f"devices/{part.device_id}/control", payload)
        # The cloud needs a moment to hear back from the machine.
        self._due[part.device_id] = time.monotonic() + 4
        self._wake.set()

    @staticmethod
    def _temperature(part: Part, body: dict[str, Any]) -> dict[str, Any]:
        zone = next((t for t in part.temperatures() if t.zone == body.get("zone")), None)
        value = body.get("value")
        if zone is None or zone.minimum is None or zone.maximum is None:
            raise ApplianceError("that temperature cannot be set")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not zone.minimum <= value <= zone.maximum:
            raise ValueError(f"the temperature must be between {zone.minimum:g} and {zone.maximum:g} °C")
        return {"temperatureInUnits": {"locationName": zone.zone.upper(), "targetTemperatureC": value, "unit": "C"}}
