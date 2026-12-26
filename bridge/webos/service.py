"""One LG webOS TV: paired once on its own screen, then followed and controlled over the LAN.

While the TV is off its network port is usually closed, so "cannot connect" is the normal look of a TV
that is off and not an error. Switching on is Wake-on-LAN, which must be allowed in the TV's settings.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiowebostv import WebOsClient
from aiowebostv.exceptions import WebOsTvError, WebOsTvPairError, WebOsTvRegistrationError

from bridge.core.endpoint import Endpoint, cap, on_off
from bridge.core.settings import read_settings, write_settings

log = logging.getLogger(__name__)

SSDP = ("239.255.255.250", 1900)
SEARCH_TARGET = "urn:lge-com:service:webos-second-screen:1"
RETRY = 15            # seconds between looks for a TV that is off
WAKE_RETRY = 2        # ... just after it was asked to switch on
WAKE_WINDOW = 40
SEARCH_EVERY = 900    # an unreachable TV may have a new address


class TvError(Exception):
    """The TV did not do what was asked; the text is for the user."""


async def discover(seconds: float = 3.0) -> list[str]:
    """Addresses of the webOS TVs that answer on this network right now."""
    loop = asyncio.get_running_loop()
    found: list[str] = []

    class Answers(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            text = data.decode("utf-8", "replace").lower()
            if ("webos" in text or "lge-com" in text) and addr[0] not in found:
                found.append(addr[0])

    transport, _ = await loop.create_datagram_endpoint(Answers, family=socket.AF_INET, local_addr=("0.0.0.0", 0))
    try:
        message = f'M-SEARCH * HTTP/1.1\r\nHOST: {SSDP[0]}:{SSDP[1]}\r\nMAN: "ssdp:discover"\r\nMX: 2\r\nST: {SEARCH_TARGET}\r\n\r\n'.encode()
        for _ in range(2):
            transport.sendto(message, SSDP)
            await asyncio.sleep(seconds / 2)
    finally:
        transport.close()
    return found


class TvEndpoint(Endpoint):
    """The TV as an on/off switch on the gateway, for scenes. It stays online while the TV is off, or it could not be switched on."""

    display_category = "switch"
    manufacturer = "LG"

    def __init__(self, third_serial: str, name: str, model: str, service: Tv) -> None:
        super().__init__(third_serial, name)
        self.model = model
        self.service = service

    def capabilities(self) -> list[dict[str, Any]]:
        return [cap("power", "1100")]

    def state(self) -> dict[str, Any]:
        return {"power": {"powerState": on_off(self.service.on)}}

    async def apply(self, state: dict[str, Any]) -> None:
        wanted = (state.get("power") or {}).get("powerState")
        if wanted not in ("on", "off", "toggle"):
            raise ValueError("a TV only takes power on, off or toggle")
        on = not self.service.on if wanted == "toggle" else wanted == "on"
        await self.service.power(on)


class Tv:
    def __init__(self, data_dir: Path, make_client: Callable[..., Any] = WebOsClient) -> None:
        self.file = data_dir / "tv.json"
        self.settings = read_settings(self.file)
        self.make_client = make_client
        self.client: Any = None
        self.endpoint: TvEndpoint | None = None
        self.error: str | None = None
        self.pairing = False
        self.on_endpoint_change: Callable[[], Awaitable[None]] | None = None
        self._wake = asyncio.Event()
        self._waking_until = 0.0
        self._last_search = time.monotonic()
        self._pair_task: asyncio.Task[None] | None = None
        self._make_endpoint()

    @property
    def configured(self) -> bool:
        return bool(self.settings.get("host") and self.settings.get("key"))

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.is_connected()

    @property
    def on(self) -> bool:
        return self.connected and bool(self.client.tv_state.is_on)

    def _make_endpoint(self) -> None:
        if not self.configured:
            self.endpoint = None
            return
        ident = str(self.settings.get("id") or self.settings["host"]).replace(":", "").replace(".", "-")
        self.endpoint = TvEndpoint(f"webos-{ident}", str(self.settings.get("name") or "LG TV"), str(self.settings.get("model") or "webOS TV"), self)

    # ----- pairing --------------------------------------------------------------------

    async def setup(self, body: dict[str, Any]) -> str:
        """Start pairing. The TV shows a question; whoever is at the TV answers it."""
        if body.get("off"):
            await self._drop()
            self.settings, self.error, self.endpoint = {}, None, None
            self.file.unlink(missing_ok=True)
            if self.on_endpoint_change is not None:
                await self.on_endpoint_change()
            return "LG TV removed"
        host = str(body.get("host") or "").strip()
        if not host:
            found = await discover()
            if not found:
                raise ValueError("no LG TV answered. Switch it on, or type its address (on the TV: Settings, Network)")
            if len(found) > 1:
                raise ValueError(f"several LG TVs answered; type one address: {', '.join(found)}")
            host = found[0]
        if not all(ch.isalnum() or ch in ".-" for ch in host):
            raise ValueError("the address should look like 192.168.1.50")
        if self._pair_task is not None:
            self._pair_task.cancel()
        self.pairing, self.error = True, None
        self._pair_task = asyncio.create_task(self._pair(host, str(body.get("name") or "").strip()))
        return f"look at the TV ({host}) and choose Accept"

    async def _pair(self, host: str, name: str) -> None:
        client = self.make_client(host)
        try:
            await client.connect()
            info = client.tv_info
            macs = dict(client.mac_addresses)
            settings = {
                "host": host,
                "key": client.client_key,
                "macs": list(macs.values()),
                "id": macs.get("wired") or next(iter(macs.values()), None) or host,
                "model": str(info.system.get("modelName") or ""),
                "name": name or "LG TV",
            }
        except WebOsTvPairError:
            self.error = "the TV did not accept: choose Accept on its screen when it asks"
            return
        except (WebOsTvError, OSError) as exc:
            self.error = f"could not reach the TV at {host}: is it on? ({exc})"
            return
        finally:
            self.pairing = False
            await self._close(client)
        await self._drop()
        self.settings = settings
        write_settings(self.file, settings)
        self._make_endpoint()
        self._wake.set()
        log.info("LG TV %s paired", settings["model"] or host)
        if self.on_endpoint_change is not None:
            await self.on_endpoint_change()

    @staticmethod
    async def _close(client: Any) -> None:
        try:
            await client.disconnect()
        except Exception as exc:  # noqa: BLE001
            log.debug("LG TV: closing: %s", exc)

    async def _drop(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            await self._close(client)

    # ----- keeping the connection ---------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        try:
            while not stop.is_set():
                self._wake.clear()
                if self.configured and not self.connected:
                    await self._connect()
                wait = WAKE_RETRY if time.monotonic() < self._waking_until and not self.connected else RETRY
                try:
                    await asyncio.wait_for(self._wake.wait(), wait)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self._drop()

    async def _connect(self) -> None:
        await self._drop()
        client = self.make_client(self.settings["host"], self.settings["key"])
        try:
            await client.connect()
        except WebOsTvRegistrationError:
            return  # it is still starting up
        except WebOsTvPairError:
            self.error = "the TV no longer knows the bridge; pair it again on the bridge's web page"
            return
        except (WebOsTvError, OSError) as exc:
            log.debug("LG TV not reachable: %s", exc)
            self._changed()
            await self._look_for_new_address()
            return
        self.client, self.error, self._waking_until = client, None, 0.0
        macs = list(client.mac_addresses.values())
        if (macs and macs != self.settings.get("macs")) or client.client_key != self.settings["key"]:
            self.settings.update(key=client.client_key, macs=macs or self.settings.get("macs"))
            write_settings(self.file, self.settings)
        await client.register_state_update_callback(self._on_state)
        self._changed()

    async def _look_for_new_address(self) -> None:
        """Routers move devices. Only the paired TV takes the key, so trying it on another one is harmless."""
        if time.monotonic() - self._last_search < SEARCH_EVERY:
            return
        self._last_search = time.monotonic()
        try:
            hosts = await discover()
        except OSError:
            return
        for host in hosts:
            if host == self.settings["host"]:
                continue
            client = self.make_client(host, self.settings["key"])
            try:
                await client.connect()
                same = bool(set(client.mac_addresses.values()) & set(self.settings.get("macs") or []))
            except (WebOsTvError, OSError):
                same = False
            finally:
                await self._close(client)
            if same:
                log.info("LG TV moved to %s", host)
                self.settings["host"] = host
                write_settings(self.file, self.settings)
                self._wake.set()
                return

    async def _on_state(self, _state: Any) -> None:
        self._changed()

    def _changed(self) -> None:
        if self.endpoint is not None:
            self.endpoint.notify_state()

    # ----- commands ------------------------------------------------------------------------

    async def power(self, on: bool) -> None:
        if not self.configured:
            raise TvError("no TV is set up")
        if on == self.on:
            return
        if not on:
            await self.client.power_off()
            return
        macs = self.settings.get("macs")
        if not macs:
            raise TvError("this TV never said its hardware address, so it cannot be switched on from here")
        waker = self.client or self.make_client(self.settings["host"], self.settings["key"])
        await waker.turn_on(macs)
        self._waking_until = time.monotonic() + WAKE_WINDOW
        self._wake.set()

    async def command(self, body: dict[str, Any]) -> None:
        """{"power": bool} | {"volume": 0-100} | {"step": 1 | -1} | {"mute": bool} | {"app": id} | {"input": id} | {"media": "play" | "pause"}"""
        if not isinstance(body, dict) or len(body) != 1:
            raise ValueError("expected exactly one command")
        (what, value), = body.items()
        try:
            if what == "power" and isinstance(value, bool):
                await self.power(value)
                return
            if not self.on:
                raise TvError("the TV is off")
            tv = self.client
            if what == "volume" and isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 100:
                await tv.set_volume(value)
            elif what == "step" and value in (1, -1):
                await (tv.volume_up() if value == 1 else tv.volume_down())
            elif what == "mute" and isinstance(value, bool):
                await tv.set_mute(value)
            elif what == "app" and value in tv.tv_state.apps:
                await tv.launch_app(value)
            elif what == "input" and any(i.get("id") == value for i in tv.tv_state.inputs.values()):
                await tv.set_input(value)
            elif what == "media" and value in ("play", "pause"):
                await (tv.play() if value == "play" else tv.pause())
            else:
                raise ValueError(f"the TV has no such command: {what}")
        except WebOsTvError as exc:
            raise TvError(f"the TV did not take it: {exc or type(exc).__name__}") from exc

    # ----- what the HTTP API serves -----------------------------------------------------------

    def view(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "configured": self.configured, "name": self.settings.get("name"), "model": self.settings.get("model"),
            "on": self.on, "starting": not self.on and time.monotonic() < self._waking_until,
            "can_wake": bool(self.settings.get("macs")), "error": self.error,
        }
        if self.on:
            s = self.client.tv_state
            source = s.inputs.get(s.current_app_id) or {}
            out.update(
                volume=s.volume, muted=s.muted, app=s.current_app_id,
                showing=source.get("label") or (s.apps.get(s.current_app_id) or {}).get("title"),
                inputs=[{"id": i.get("id"), "app": key, "label": i.get("label") or i.get("id"), "connected": bool(i.get("connected"))} for key, i in s.inputs.items()],
                apps=[{"id": key, "title": a.get("title") or key} for key, a in s.apps.items() if key not in s.inputs],
            )
        return out

    def status(self) -> dict[str, Any]:
        """For the setup page. Never includes the pairing key."""
        return {
            "configured": self.configured, "host": self.settings.get("host"), "name": self.settings.get("name"), "model": self.settings.get("model"),
            "pairing": self.pairing, "on": self.on, "can_wake": bool(self.settings.get("macs")), "error": self.error,
        }
