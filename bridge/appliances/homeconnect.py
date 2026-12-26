"""Home Connect (Bosch, Siemens, Neff, Gaggenau): the official cloud API.

Signing in uses OAuth's device flow: the setup page shows a link and a code, the user approves on any
device, and the bridge collects the tokens. It needs no redirect address, which a box on a home network
does not have. After that one event stream carries every change, so the daily allowance of 1,000
requests is spent only on (re)connecting and on commands.

Spec: https://apiclient.home-connect.com/hcsdk-production.yaml, https://api-docs.home-connect.com/
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import aiohttp

from bridge.appliances.model import Appliance, ApplianceError, Kind, State, steady_end, words
from bridge.core.settings import read_settings, write_settings

log = logging.getLogger(__name__)

HOST = "https://api.home-connect.com"
MIME = "application/vnd.bsh.sdk.v1+json"
SCOPES = "IdentifyAppliance Dishwasher Washer Dryer WasherDryer"
KINDS: dict[str, Kind] = {"Dishwasher": "dishwasher", "Washer": "washer", "WasherDryer": "washer", "Dryer": "dryer"}
STATES: dict[str, State] = {
    "Inactive": "off", "Ready": "ready", "DelayedStart": "scheduled", "Run": "running", "Pause": "paused",
    "ActionRequired": "attention", "Finished": "finished", "Error": "error", "Aborting": "running",
}
NOTICES = {
    "Dishcare.Dishwasher.Event.SaltNearlyEmpty": "Salt is low",
    "Dishcare.Dishwasher.Event.RinseAidNearlyEmpty": "Rinse aid is low",
}
TIMEOUT = aiohttp.ClientTimeout(total=20)
STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=180)  # keep-alives come about once a minute
RETRY_MIN, RETRY_MAX = 30, 1800
PENDING = {"authorization_pending", "slow_down"}


class SignInNeeded(ApplianceError):
    """No tokens, or Home Connect no longer accepts them."""


class RateLimited(ApplianceError):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"Home Connect asks to wait {max(1, seconds // 60)} min (its request limit)")
        self.seconds = seconds


def last(value: Any) -> str:
    """`BSH.Common.EnumType.DoorState.Open` -> `Open`."""
    return str(value).rsplit(".", 1)[-1]


class Machine:
    """One appliance and the latest value of every key it reported."""

    def __init__(self, info: dict[str, Any]) -> None:
        self.info = info
        self.online = bool(info.get("connected"))
        self.values: dict[str, Any] = {}
        self.updated = time.time()
        self._ends_at: float | None = None

    @property
    def ha_id(self) -> str:
        return str(self.info["haId"])

    @property
    def state(self) -> State:
        if last(self.values.get("BSH.Common.Setting.PowerState")) in ("Off", "Standby"):
            return "off"
        raw = self.values.get("BSH.Common.Status.OperationState")
        return STATES.get(last(raw), "unknown") if raw else "unknown"

    def take(self, items: list[dict[str, Any]]) -> None:
        now = time.time()
        for item in items:
            key = item.get("key")
            if not key:
                continue
            self.values[key] = item.get("value")
            if key == "BSH.Common.Option.RemainingProgramTime" and isinstance(item.get("value"), (int, float)):
                self._ends_at = steady_end(self._ends_at, item["value"], now)
        if self.state not in ("running", "paused"):
            # What the last program reported says nothing about the next one.
            self._ends_at = None
            for key in ("RemainingProgramTime", "ProgramProgress"):
                self.values.pop(f"BSH.Common.Option.{key}", None)
        self.updated = now

    def view(self) -> Appliance:
        v, state = self.values, self.state
        running = state in ("running", "paused")
        program = v.get("BSH.Common.Root.ActiveProgram") or v.get("BSH.Common.Root.SelectedProgram")
        door = last(v["BSH.Common.Status.DoorState"]) if v.get("BSH.Common.Status.DoorState") else None
        start_in = v.get("BSH.Common.Option.StartInRelative")
        actions: list[str] = []
        if self.online:
            if state in ("running", "scheduled", "paused") and v.get("BSH.Common.Status.RemoteControlActive") is not False:
                actions.append("stop")
            if state == "ready" and program and v.get("BSH.Common.Status.RemoteControlStartAllowed") is True:
                actions.append("start")
        return Appliance(
            id=self.ha_id,
            source="homeconnect",
            kind=KINDS.get(str(self.info.get("type")), "other"),
            name=str(self.info.get("name") or self.info.get("type")),
            brand=str(self.info.get("brand") or "").capitalize(),
            model=str(self.info.get("vib") or ""),
            online=self.online,
            state=state if self.online else "off" if state == "off" else "unknown",
            phase=f"Starts in {round(start_in / 60)} min" if state == "scheduled" and isinstance(start_in, (int, float)) else None,
            program=words(last(program)) if program and state != "off" else None,
            ends_at=self._ends_at if running else None,
            progress=int(v["BSH.Common.Option.ProgramProgress"]) if running and isinstance(v.get("BSH.Common.Option.ProgramProgress"), (int, float)) else None,
            door=None if door is None else "open" if door == "Open" else "closed",
            notices=[text for key, text in NOTICES.items() if last(v.get(key)) == "Present"],
            actions=actions,
            updated=self.updated,
        )


class HomeConnect:
    """Signs in, keeps the appliances current, and passes commands on."""

    name = "homeconnect"

    def __init__(self, session: aiohttp.ClientSession, data_dir: Path, host: str = HOST) -> None:
        self.session = session
        self.host = host
        self.file = data_dir / "homeconnect.json"
        self.settings = read_settings(self.file)
        self.machines: dict[str, Machine] = {}
        self.error: str | None = None
        self.sign_in: dict[str, Any] | None = None  # the link and code to show while waiting for approval
        self._access: tuple[str, float] | None = None
        self._token_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._sign_in_task: asyncio.Task[None] | None = None

    @property
    def configured(self) -> bool:
        return bool(self.settings.get("client_id"))

    @property
    def signed_in(self) -> bool:
        return bool(self.settings.get("refresh_token"))

    def appliances(self) -> list[Appliance]:
        return [m.view() for m in self.machines.values()]

    def status(self) -> dict[str, Any]:
        """For the setup page. Never includes the secret or the tokens."""
        return {
            "configured": self.configured,
            "client_id": self.settings.get("client_id"),
            "signed_in": self.signed_in,
            "sign_in": {k: self.sign_in[k] for k in ("url", "code")} if self.sign_in else None,
            "appliances": [m.info.get("name") for m in self.machines.values()],
            "error": self.error,
        }

    # ----- signing in ---------------------------------------------------------------

    async def setup(self, body: dict[str, Any]) -> str:
        client_id = str(body.get("client_id") or "").strip()
        self._stop_sign_in()
        if not client_id:
            self.settings, self._access, self.error = {}, None, None
            self.machines.clear()
            self.file.unlink(missing_ok=True)
            self._wake.set()
            return "Home Connect switched off"
        secret = str(body.get("client_secret") or "").strip()
        if not secret and client_id == self.settings.get("client_id"):
            secret = self.settings.get("client_secret") or ""
        # Asked first, saved after: a typing mistake must not cost a sign-in that works.
        reply = await self._form("/security/oauth/device_authorization", {"client_id": client_id, "scope": SCOPES})
        if "device_code" not in reply:
            raise ValueError(f"Home Connect refused: {reply.get('error_description') or reply.get('error') or 'no code'}")
        self.settings = {"client_id": client_id, "client_secret": secret}
        self._access = None
        self.machines.clear()
        write_settings(self.file, self.settings)
        self.sign_in = {
            "url": reply.get("verification_uri_complete") or reply.get("verification_uri"),
            "code": reply.get("user_code"),
        }
        self.error = None
        self._sign_in_task = asyncio.create_task(self._await_approval(reply))
        return "Open the link, sign in with your Home Connect account and approve"

    def _stop_sign_in(self) -> None:
        if self._sign_in_task is not None:
            self._sign_in_task.cancel()
        self._sign_in_task = self.sign_in = None

    async def _await_approval(self, code: dict[str, Any]) -> None:
        interval = max(1, int(code.get("interval") or 5))
        deadline = time.monotonic() + int(code.get("expires_in") or 300)
        form = {"grant_type": "device_code", "device_code": code["device_code"], "client_id": self.settings["client_id"]}
        if self.settings.get("client_secret"):
            form["client_secret"] = self.settings["client_secret"]
        problem = "the sign-in link expired; press Sign in again"
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            try:
                reply = await self._form("/security/oauth/token", form)
            except ApplianceError:
                continue  # a dropped connection; the code is still good
            if reply.get("refresh_token"):
                self._keep_tokens(reply)
                self.sign_in = self.error = None
                self._wake.set()
                log.info("Home Connect: signed in")
                return
            if reply.get("error") not in PENDING:
                problem = f"sign-in failed: {reply.get('error_description') or reply.get('error')}"
                break
            if reply.get("error") == "slow_down":
                interval += 5
        self.sign_in, self.error = None, problem

    def _keep_tokens(self, reply: dict[str, Any]) -> None:
        self._access = (str(reply["access_token"]), time.monotonic() + float(reply.get("expires_in") or 3600) - 300)
        if reply.get("refresh_token"):
            self.settings["refresh_token"] = reply["refresh_token"]
            write_settings(self.file, self.settings)

    async def _token(self) -> str:
        async with self._token_lock:
            if self._access is not None and time.monotonic() < self._access[1]:
                return self._access[0]
            if not self.signed_in:
                raise SignInNeeded("sign in to Home Connect on the bridge's web page")
            form = {"grant_type": "refresh_token", "refresh_token": self.settings["refresh_token"], "client_id": self.settings["client_id"]}
            if self.settings.get("client_secret"):
                form["client_secret"] = self.settings["client_secret"]
            reply = await self._form("/security/oauth/token", form)
            if not reply.get("access_token"):
                if reply.get("error") in ("invalid_grant", "unauthorized_client", "invalid_client"):
                    self.settings.pop("refresh_token", None)
                    write_settings(self.file, self.settings)
                    raise SignInNeeded("Home Connect ended the sign-in; sign in again on the bridge's web page")
                raise ApplianceError(f"Home Connect gave no access: {reply.get('error_description') or reply.get('error')}")
            self._keep_tokens(reply)
            assert self._access is not None
            return self._access[0]

    # ----- requests ------------------------------------------------------------------

    async def _form(self, path: str, form: dict[str, str]) -> dict[str, Any]:
        try:
            async with self.session.post(self.host + path, data=form, timeout=TIMEOUT) as res:
                self._check_limit(res)
                reply = await res.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise ApplianceError(f"Home Connect did not answer: {exc or type(exc).__name__}") from exc
        return reply if isinstance(reply, dict) else {}

    @staticmethod
    def _check_limit(res: aiohttp.ClientResponse) -> None:
        if res.status == 429:
            wait = res.headers.get("Retry-After", "")
            raise RateLimited(int(wait) if wait.isdigit() else 600)

    async def _call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {await self._token()}", "Accept": MIME, "Accept-Language": "en-GB"}
        if body is not None:
            headers["Content-Type"] = MIME
        try:
            async with self.session.request(method, f"{self.host}/api/homeappliances{path}", headers=headers, data=None if body is None else json.dumps(body), timeout=TIMEOUT) as res:
                self._check_limit(res)
                text = await res.text()
                if res.status == 401:
                    self._access = None
                try:
                    reply = json.loads(text) if text.strip() else {}
                except ValueError:
                    reply = {}  # an error page from something in between
                if res.status >= 400:
                    error = reply.get("error") or {}
                    raise ApplianceError(str(error.get("description") or error.get("key") or f"Home Connect answered {res.status}"))
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise ApplianceError(f"Home Connect did not answer: {exc or type(exc).__name__}") from exc
        return reply.get("data") or {}

    # ----- keeping current --------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        delay = RETRY_MIN
        while not stop.is_set():
            self._wake.clear()
            wait: float | None = None
            if self.signed_in:
                began = time.monotonic()
                try:
                    await self._until_changed(self._follow())
                    wait = 0 if self._wake.is_set() else RETRY_MIN
                except SignInNeeded as exc:
                    self.error = str(exc)
                except RateLimited as exc:
                    self.error, wait = str(exc), exc.seconds
                except (ApplianceError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    self.error = str(exc) or "the connection to Home Connect dropped"
                    delay = RETRY_MIN if time.monotonic() - began > 600 else min(delay * 2, RETRY_MAX)
                    wait = delay
                    log.info("Home Connect: %s; next try in %d s", self.error, wait)
            if wait != 0:
                try:
                    await asyncio.wait_for(self._wake.wait(), wait)
                except asyncio.TimeoutError:
                    pass

    async def _until_changed(self, work: Any) -> None:
        """Run `work`, dropping it when the settings change underneath it."""
        task, wake = asyncio.ensure_future(work), asyncio.ensure_future(self._wake.wait())
        try:
            await asyncio.wait({task, wake}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                task.result()
        finally:
            for t in (task, wake):
                t.cancel()
            await asyncio.gather(task, wake, return_exceptions=True)

    async def _follow(self) -> None:
        """Open the stream first and read the appliances after, so nothing falls between the two."""
        headers = {"Authorization": f"Bearer {await self._token()}", "Accept": "text/event-stream", "Accept-Language": "en-GB"}
        async with self.session.get(f"{self.host}/api/homeappliances/events", headers=headers, timeout=STREAM_TIMEOUT) as res:
            self._check_limit(res)
            if res.status == 401:
                self._access = None
            if res.status != 200:
                raise ApplianceError(f"Home Connect's event stream answered {res.status}")
            await self._read_all()
            self.error = None
            event: dict[str, str] = {}
            async for raw in res.content:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line:
                    field, _, value = line.partition(":")
                    event[field] = event[field] + "\n" + value.strip() if field == "data" and "data" in event else value.strip()
                elif event:
                    await self._on_event(event)
                    event = {}

    async def _read_all(self) -> None:
        found = {str(a["haId"]): a for a in (await self._call("GET", "")).get("homeappliances") or [] if a.get("haId") and a.get("type") in KINDS}
        self.machines = {ha_id: self.machines.get(ha_id) or Machine(info) for ha_id, info in found.items()}
        for ha_id, info in found.items():
            machine = self.machines[ha_id]
            machine.info, machine.online = info, bool(info.get("connected"))
            if machine.online:
                await self._read(machine)

    async def _read(self, machine: Machine) -> None:
        path = f"/{machine.ha_id}"
        items: list[dict[str, Any]] = []
        items += (await self._call("GET", f"{path}/status")).get("status") or []
        items += (await self._call("GET", f"{path}/settings")).get("settings") or []
        machine.take(items)
        for root, which in (("SelectedProgram", "selected"), ("ActiveProgram", "active")):
            if which == "active" and machine.state not in ("running", "paused", "scheduled"):
                machine.take([{"key": "BSH.Common.Root.ActiveProgram", "value": None}])
                continue  # asking anyway answers 404, and errors count towards a block
            if which == "selected" and machine.state != "ready":
                continue
            try:
                program = await self._call("GET", f"{path}/programs/{which}")
            except RateLimited:
                raise
            except ApplianceError as exc:
                log.debug("Home Connect: no %s program: %s", which, exc)
                continue
            machine.take([{"key": f"BSH.Common.Root.{root}", "value": program.get("key")}, *(program.get("options") or [])])

    async def _on_event(self, event: dict[str, str]) -> None:
        kind = event.get("event")
        if kind in (None, "KEEP-ALIVE"):
            return
        try:
            data = json.loads(event.get("data") or "{}")
        except ValueError:
            data = {}
        if kind in ("PAIRED", "DEPAIRED"):
            await self._read_all()
            return
        machine = self.machines.get(event.get("id") or str(data.get("haId")))
        if machine is None:
            return
        if kind == "DISCONNECTED":
            machine.online = False
        elif kind == "CONNECTED":
            machine.online = True
            await self._read(machine)
        else:
            machine.online = True
            machine.take(data.get("items") or [])

    # ----- commands -----------------------------------------------------------------------

    async def act(self, ha_id: str, action: str, body: dict[str, Any]) -> None:
        machine = self.machines.get(ha_id)
        if machine is None:
            raise LookupError("no such appliance")
        if action not in machine.view().actions:
            raise ApplianceError("it cannot do that right now; starting needs Remote Start switched on at the machine" if action == "start" else "it cannot do that right now")
        if action == "stop":
            await self._call("DELETE", f"/{ha_id}/programs/active")
        elif action == "start":
            program = await self._call("GET", f"/{ha_id}/programs/selected")
            # Options such as the remaining time are the machine's to report, not ours to set.
            options = [{"key": o["key"], "value": o["value"]} for o in program.get("options") or [] if not str(o.get("key")).startswith("BSH.Common.")]
            await self._call("PUT", f"/{ha_id}/programs/active", {"data": {"key": program["key"], "options": options}})
