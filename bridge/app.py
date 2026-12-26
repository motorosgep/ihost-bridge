"""Application wiring: gateway client, registry, vendor adapters and the web server."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import signal
import socket
import time
from typing import Any

import aiohttp
from aiohttp import web

from bridge import __version__
from bridge.config import Config
from bridge.core.registry import Registry
from bridge.cube.client import CubeAuthError, CubeClient, CubeError
from bridge.cube.server import make_app

log = logging.getLogger(__name__)

LOCAL_GATEWAY_NAMES = {"ihost", "ihost.local", "localhost", "127.0.0.1"}


class BridgeApp:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.client: CubeClient | None = None
        self.registry: Registry | None = None
        self.message = "starting"
        self._token_task: asyncio.Task | None = None
        self._devices: list[Any] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._late_sync_running = False
        self.recorder: Any = None
        self._offline_since: float | None = None
        self._last_recovery = 0.0
        self.solar: Any = None
        self.deco: Any = None
        self.room: Any = None
        self.homeconnect: Any = None
        self.thinq: Any = None
        self.tv: Any = None
        self._gateway_ip: str | None = None
        self._hub_tokens: dict[str, float] = {}  # tokens apps showed us, and until when they count as checked
        from bridge.auth import SetupAuth

        self.auth = SetupAuth(cfg.data_dir)
        self._pin_reset_pending = False
        self._webhook_sources: set[str] = set()
        self._webhook_warned = False

    # ----- lifecycle ---------------------------------------------------------

    async def run(self) -> None:
        cfg = self.cfg
        self._loop = asyncio.get_running_loop()
        # Fresh connection per request: the gateway resets pooled keep-alive sockets after a short idle time.
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True)) as session:
            self.client = CubeClient(session, cfg.cube.host, cfg.cube.app_name, cfg.data_dir)
            service_address = self._service_address()
            self.registry = Registry(self.client, cfg.data_dir, service_address)

            if cfg.midea.enabled:
                await self._setup_midea()

            from bridge.solar.service import SolarService

            self.solar = SolarService(session, cfg.data_dir, cfg.solar)
            self.solar.on_endpoint_change = self._solar_endpoint_changed
            if self.solar.configured:
                await self.solar.tick()  # read the plant once now, so it is registered with the first sync

            from bridge.deco.service import DecoService

            self.deco = DecoService(cfg.data_dir, cfg.deco)
            self.deco.known_ips = self._known_ips
            await self._learn_gateway_ip()
            if self.deco.configured:
                await self.deco.tick()  # read the mesh once now, so the Network screen has data right away

            self._start_home_providers(session)
            if self.tv is not None and self.tv.endpoint is not None:
                self.registry.add(self.tv.endpoint)

            stop = asyncio.Event()
            recorder_task: asyncio.Task[None] | None = None
            if cfg.recorder.enabled:
                from bridge.core.recorder import Recorder

                self.recorder = Recorder(
                    self.client,
                    session,
                    cfg.data_dir / "history.sqlite",
                    snapshot_interval=cfg.recorder.snapshot_interval,
                    retention_days=cfg.recorder.retention_days,
                    energy_lookup=self._energy_log_for,
                )

            runner = web.AppRunner(make_app(self))
            await runner.setup()
            await web.TCPSite(runner, "0.0.0.0", cfg.cube.port).start()
            log.info("ihost-bridge %s: web UI on port %d, gateway callback %s", __version__, cfg.cube.port, service_address)
            butter_runner, butter_task = await self._start_butter_web(stop)

            await self._initial_sync()
            if self.recorder is not None:
                recorder_task = asyncio.create_task(self.recorder.run(stop))
            solar_task = asyncio.create_task(self.solar.run(stop))
            deco_task = asyncio.create_task(self.deco.run(stop))
            from bridge.climate.room import RoomControl

            self.room = RoomControl(cfg.data_dir, self.client.list_devices, self._heat_zone)
            room_task = asyncio.create_task(self.room.run(stop))

            home_tasks = [asyncio.create_task(self._keep_running(p, stop)) for p in (self.homeconnect, self.thinq, self.tv) if p is not None]

            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, stop.set)
                except NotImplementedError:  # not on this platform
                    pass
            try:
                while not stop.is_set():
                    try:
                        await asyncio.wait_for(stop.wait(), 60)
                    except asyncio.TimeoutError:
                        await self._housekeeping()
            finally:
                log.info("Shutting down")
                if recorder_task is not None:
                    recorder_task.cancel()
                solar_task.cancel()
                deco_task.cancel()
                room_task.cancel()
                for task in home_tasks:
                    task.cancel()
                await asyncio.gather(*home_tasks, return_exceptions=True)
                if butter_task is not None:
                    butter_task.cancel()
                if butter_runner is not None:
                    await butter_runner.cleanup()
                for dev in self._devices:
                    try:
                        dev.close()
                    except Exception:  # noqa: BLE001
                        pass
                await runner.cleanup()

    async def _start_butter_web(self, stop: asyncio.Event) -> tuple[web.AppRunner | None, asyncio.Task[None] | None]:
        """Butter's web build on its own port, with a forward to the gateway (see butter_web.py)."""
        cfg = self.cfg.butter
        if not cfg.enabled:
            return None, None
        from bridge.butter_web import WebBuildUpdater, make_butter_app

        web_dir = cfg.web_dir or self.cfg.data_dir / "butter-web"
        runner = web.AppRunner(make_butter_app(self.cfg.cube.host, web_dir))
        await runner.setup()
        try:
            await web.TCPSite(runner, "0.0.0.0", cfg.port).start()
        except OSError as exc:
            log.warning("Butter web: cannot listen on port %d: %s", cfg.port, exc)
            await runner.cleanup()
            return None, None
        log.info("Butter web on port %d (build in %s)", cfg.port, web_dir)
        task = None
        if cfg.auto_update:
            updater = WebBuildUpdater(cfg, web_dir, self.cfg.data_dir / "butter-web.json")
            task = asyncio.create_task(updater.run(stop))
        return runner, task

    def _energy_log_for(self, serial: str) -> Any:
        """The bridge's own energy counter log for a gateway serial, if that device is one of ours."""
        if not self.registry:
            return None
        endpoint = self.registry.endpoint_by_serial(serial)
        return endpoint.energy_log if endpoint is not None else None

    def _service_address(self) -> str:
        cfg = self.cfg.cube
        host = cfg.service_host
        if not host:
            if cfg.host in LOCAL_GATEWAY_NAMES:
                host = "ihost"  # running as an add-on on the gateway itself (host network)
            else:
                host = _local_ip_towards(cfg.host)
        return f"http://{host}:{cfg.port}/webhook"

    async def _initial_sync(self) -> None:
        assert self.client and self.registry
        if not self.client.token:
            self.message = "No gateway token yet: open the web UI and press Get Token"
            log.warning(self.message)
            return
        ok, message = await self.sync()
        self.message = message
        if not ok:
            log.warning(message)

    async def _housekeeping(self) -> None:
        assert self.client and self.registry
        self.registry.sample_energy_all()
        self._remember_pushed_attributes()
        if self.client.token and self.client.token_valid and not self.registry.synced:
            await self.sync()
        await self._recover_moved_appliances()
        if self._gateway_ip is None:
            await self._learn_gateway_ip()

    OFFLINE_GRACE = 240.0  # seconds an appliance may stay offline before we go looking for it
    RECOVERY_INTERVAL = 600.0  # at most one LAN rediscovery per ten minutes

    async def _recover_moved_appliances(self) -> None:
        """Routers re-lease addresses; when appliances stay offline, look for them on the LAN again."""
        assert self.registry
        if not self.cfg.midea.enabled or not self._devices:
            return
        offline = [ep for ep in self.registry.endpoints.values() if getattr(ep, "device", None) is not None and not ep.online]
        now = time.monotonic()
        if not offline:
            self._offline_since = None
            return
        if self._offline_since is None:
            self._offline_since = now
            return
        if now - self._offline_since < self.OFFLINE_GRACE or now - self._last_recovery < self.RECOVERY_INTERVAL:
            return
        self._last_recovery = now
        from bridge.midea.common import discover_devices

        loop = asyncio.get_running_loop()
        infos = await loop.run_in_executor(None, discover_devices)
        current = {int(dev.device_id): getattr(dev, "ip_address", None) or getattr(dev, "_ip_address", None) for dev in self._devices}
        moved = [did for did, info in infos.items() if int(did) in current and info.get("ip_address") and info["ip_address"] != current[int(did)]]
        if not moved:
            log.info("%d appliance(s) offline; LAN discovery found no address change", len(offline))
            return
        log.warning("Appliance(s) %s answer from a new address; reconnecting", moved)
        await self.reload_midea()
        self._offline_since = None

    PUSHED_ATTRIBUTES = ("outdoor_temperature", "total_energy_consumption", "total_produced_energy", "status_heating", "status_dhw")

    def _remember_pushed_attributes(self) -> None:
        """Persist the attributes that only arrive by push, so a restart can pre-seed them."""
        seen_file = self.cfg.data_dir / "midea-seen.json"
        try:
            seen = json.loads(seen_file.read_text())
        except Exception:  # noqa: BLE001
            return
        changed = False
        for dev in self._devices:
            entry = seen.get(str(dev.device_id))
            if entry is None:
                continue
            latest = {k: dev.attributes.get(k) for k in self.PUSHED_ATTRIBUTES if dev.attributes.get(k) is not None}
            if latest and latest != entry.get("last_attributes"):
                entry["last_attributes"] = latest
                changed = True
        if changed:
            try:
                seen_file.write_text(json.dumps(seen, indent=2))
            except OSError as exc:
                log.warning("Could not write %s: %s", seen_file, exc)

    def _attach_energy(self, endpoint: Any) -> bool:
        """Give the endpoint an energy log if its appliance has a counter. Returns True if newly attached."""
        from bridge.core.energy import EnergyLog

        if endpoint.energy_log is not None:
            return False
        value = endpoint.energy_counter_kwh()
        if value is None:
            return False
        endpoint.energy_log = EnergyLog(self.cfg.data_dir / "energy" / f"{endpoint.third_serial}.json")
        endpoint.energy_log.record(value)
        log.info("Energy metering enabled for %s (counter at %.2f kWh)", endpoint.name, value)
        return True

    # ----- solar ---------------------------------------------------------------

    async def _solar_endpoint_changed(self) -> None:
        """Register the solar plant with the gateway when it appears, is replaced or gains its energy counter."""
        assert self.registry and self.solar
        endpoint = self.solar.endpoint
        for ep in [ep for ep in self.registry.endpoints.values() if ep.manufacturer == "Huawei" and ep is not endpoint]:
            self.registry.remove(ep.third_serial)
        if endpoint is None:
            return
        self._attach_energy(endpoint)
        if endpoint.third_serial not in self.registry.endpoints:
            self.registry.add(endpoint)
        if self._loop is not None and self.client and self.client.token and self.registry.synced:
            await self.sync()

    async def save_solar(self, body: dict[str, Any]) -> str:
        assert self.registry and self.solar
        self.solar.save_settings(body)
        if not self.solar.sources["kiosk"] and self.solar.endpoint is not None:
            self.registry.remove(self.solar.endpoint.third_serial)
            self.solar.endpoint = None
        await self.solar.tick(force=True)
        st = self.solar.status()
        parts = []
        if self.solar.sources["kiosk"]:
            parts.append(f"kiosk: {st['kiosk_error']}" if st["kiosk_error"] else f"kiosk: {st['plant']}, {st['power_kw'] or 0:.2f} kW now")
        if self.solar.sources["api"]:
            parts.append(f"API: {st['api_error']}" if st["api_error"] else f"API: reading history for {st['api_plant']['name'] if st['api_plant'] else 'the plant'}")
        return "; ".join(parts) or "solar switched off"

    # ----- appliances and the TV ---------------------------------------------------

    def _start_home_providers(self, session: aiohttp.ClientSession) -> None:
        """Each on its own: one that cannot start must not take the heating down with it."""

        def homeconnect() -> Any:
            from bridge.appliances.homeconnect import HomeConnect

            return HomeConnect(session, self.cfg.data_dir)

        def thinq() -> Any:
            from bridge.appliances.thinq import Thinq

            return Thinq(session, self.cfg.data_dir)

        def tv() -> Any:
            from bridge.webos.service import Tv

            service = Tv(self.cfg.data_dir)
            service.on_endpoint_change = self._tv_endpoint_changed
            return service

        for make in (homeconnect, thinq, tv):
            try:
                setattr(self, make.__name__, make())
            except Exception:  # noqa: BLE001
                log.exception("%s did not start; the rest of the bridge carries on", make.__name__)

    async def _keep_running(self, provider: Any, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await provider.run(stop)
            except Exception:  # noqa: BLE001
                log.exception("%s stopped; starting it again in a minute", type(provider).__name__)
                await asyncio.sleep(60)

    async def _tv_endpoint_changed(self) -> None:
        """Register the TV with the gateway when it is paired, replaced or removed."""
        assert self.registry and self.tv
        endpoint = self.tv.endpoint
        for third in [t for t in self.registry.endpoints if t.startswith("webos-")]:
            self.registry.remove(third)
        if endpoint is not None:
            self.registry.add(endpoint)
            if self.client and self.client.token and self.registry.synced:
                await self.sync()

    # ----- Deco ------------------------------------------------------------------

    async def _learn_gateway_ip(self) -> None:
        if not self.client:
            return
        try:
            self._gateway_ip = (await self.client.bridge_info()).get("ip") or None
        except Exception as exc:  # noqa: BLE001
            log.debug("gateway info failed: %s", exc)

    def _known_ips(self) -> dict[str, str]:
        """Addresses of devices the bridge itself knows, so the network list can name them."""
        out: dict[str, str] = {}
        if self._gateway_ip:
            out[self._gateway_ip] = "iHost"
        for dev in self._devices:
            ip = getattr(dev, "ip_address", None) or getattr(dev, "_ip_address", None)
            if ip:
                out[str(ip)] = str(dev.name)
        return out

    def _heat_zone(self) -> Any:
        """The heat pump's space-heating zone (zone 1) endpoint, or None without a heat pump."""
        from bridge.midea.heatpump import HeatPumpZoneEndpoint

        if self.registry is None:
            return None
        return next((ep for ep in self.registry.endpoints.values() if isinstance(ep, HeatPumpZoneEndpoint) and ep.zone == 0), None)

    async def save_deco(self, body: dict[str, Any]) -> str:
        assert self.registry and self.deco
        self.deco.save_settings(body)
        if not self.deco.configured:
            return "Deco switched off"
        await self.deco.tick(force=True)
        st = self.deco.status()
        if st["error"]:
            return f"saved; {st['error']}"
        return f"connected: {st['units']} Deco unit(s), {st['clients_online']} client(s) online, {st['reservations']} reservation(s)"

    def webhook_source_ok(self, ip: str | None) -> bool:
        """Gateway directives carry no credentials, so only the gateway's own addresses may send them:
        loopback, the gateway's reported IP, what its host name resolves to, and (as an add-on on the
        gateway's host network) this machine's own LAN address."""
        if self.cfg.cube.webhook_any_source:
            return True
        ip = (ip or "").removeprefix("::ffff:")
        try:
            if ipaddress.ip_address(ip).is_loopback:
                return True
        except ValueError:
            return False
        if not self._webhook_sources:
            self._webhook_sources = self._gateway_addresses()
        if ip in self._webhook_sources:
            return True
        # The gateway may have moved (new DHCP lease): look again before refusing.
        self._webhook_sources = self._gateway_addresses()
        if not self._webhook_sources:
            if not self._webhook_warned:
                log.warning("Gateway address unknown: accepting directives from any address until it is known")
                self._webhook_warned = True
            return True
        if ip not in self._webhook_sources:
            log.warning("Refused a directive from %s: not the gateway (%s); set cube.webhook_any_source if this is wrong", ip, ", ".join(sorted(self._webhook_sources)))
            return False
        return True

    def _gateway_addresses(self) -> set[str]:
        out: set[str] = set()
        if self._gateway_ip:
            out.add(self._gateway_ip)
        try:
            out.update(socket.gethostbyname_ex(self.cfg.cube.host.split(":")[0])[2])
        except OSError:
            pass
        if self.cfg.cube.host in LOCAL_GATEWAY_NAMES or self._gateway_ip:
            try:
                out.add(_local_ip_towards(self._gateway_ip or "8.8.8.8"))
            except OSError:
                pass
        out.discard("0.0.0.0")
        return out

    HUB_TOKEN_TTL = 600.0

    async def hub_token_ok(self, token: str | None) -> bool:
        """Whether an app's gateway access token is genuine: the gateway itself is asked, and the answer
        remembered for ten minutes. Apps that may see or change the network must hold one."""
        if not token or not self.client:
            return False
        now = time.monotonic()
        until = self._hub_tokens.get(token)
        if until is not None and until > now:
            return True
        ok = await self.client.token_works(token)
        if ok:
            self._hub_tokens = {t: u for t, u in self._hub_tokens.items() if u > now}
            self._hub_tokens[token] = now + self.HUB_TOKEN_TTL
        return ok

    # ----- gateway actions -----------------------------------------------------

    # Devices earlier versions put on the gateway and this one no longer does.
    RETIRED = ("deco-internet",)  # the Deco "Internet" contact sensor (0.4.0)

    async def _retire_devices(self) -> None:
        """Delete retired devices from the gateway, once each (the serial map then forgets them)."""
        assert self.client and self.registry
        for third in self.RETIRED:
            serial = self.registry.serials.get(third)
            if not serial or third in self.registry.endpoints:
                continue
            try:
                await self.client.delete_device(serial)
            except Exception as exc:  # noqa: BLE001
                # 110000: no such device (already deleted on the gateway). Anything else: try at the next sync.
                if not (isinstance(exc, CubeError) and "110000" in str(exc)):
                    log.warning("Could not remove %s from the gateway: %s", third, exc)
                    continue
            self.registry.forget(third)
            log.info("Removed %s from the gateway (no longer provided)", third)

    async def sync(self) -> tuple[bool, str]:
        assert self.client and self.registry
        if not self.client.token:
            return False, "no gateway token"
        try:
            mapping = await self.registry.sync()
        except CubeAuthError as exc:
            self.message = f"Gateway rejected the token ({exc}); press Get Token"
            return False, self.message
        except CubeError as exc:
            self.message = f"Sync failed: {exc}"
            return False, self.message
        except Exception as exc:  # noqa: BLE001
            self.message = f"Sync failed: {exc}"
            log.exception("sync failed")
            return False, self.message
        # The gateway keeps the last online flag it was told, also across a new
        # DiscoveryRequest, so report every endpoint's current state and push its values.
        for ep in self.registry.endpoints.values():
            try:
                await self.client.report_online(mapping.get(ep.third_serial) or self.registry.serial_of(ep) or "", ep.third_serial, ep.online)
            except Exception as exc:  # noqa: BLE001
                log.debug("online report failed: %s", exc)
        try:
            await self.registry.report_all()
        except Exception as exc:  # noqa: BLE001
            log.debug("state report after sync failed: %s", exc)
        self.message = f"Synced {len(mapping)} device(s) with the gateway"
        await self._retire_devices()
        await self._ensure_cards()
        return True, self.message

    async def _ensure_cards(self) -> None:
        """Register the bridge's custom UI cards on the gateway (idempotent)."""
        from bridge.cards.heatpump import CARD_LABEL, card_data
        from bridge.cards.heatpump import CardRegistrar

        assert self.client and self.registry
        if not self.cfg.cards.heatpump or not card_data(self.registry.endpoints).get("found"):
            return
        base = await self._public_base_url()
        try:
            await CardRegistrar(self.client, self.cfg.data_dir).ensure(CARD_LABEL, base, "/cards/heatpump", "/cards/heatpump/drawer")
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not register the heat pump card: %s", exc)

    async def _public_base_url(self) -> str:
        """Address a browser on the LAN can use to reach this bridge (for card iframes)."""
        cfg = self.cfg.cube
        host = cfg.public_host
        if not host:
            if cfg.host in LOCAL_GATEWAY_NAMES:
                try:
                    host = (await self.client.bridge_info()).get("ip") if self.client else None  # add-on: the gateway's own IP
                except Exception:  # noqa: BLE001
                    host = None
            host = host or _local_ip_towards(cfg.host if cfg.host not in LOCAL_GATEWAY_NAMES else "8.8.8.8")
        return f"http://{host}:{cfg.port}"

    def request_token(self) -> bool:
        """Start polling the gateway for a token; returns False if already polling."""
        if self._token_task and not self._token_task.done():
            return False
        self._token_task = asyncio.ensure_future(self._token_flow())
        return True

    def request_pin_reset(self) -> bool:
        """Clear the setup PIN once someone presses Allow on the iHost (proof they can sign in to it)."""
        self._pin_reset_pending = True
        started = self.request_token()
        if not started:
            log.info("Setup PIN reset will happen with the token request already waiting for Allow")
        return True

    async def _token_flow(self) -> None:
        assert self.client
        self.message = "Waiting for you to press Allow on the iHost (5 minutes)"
        log.info(self.message)
        if await self.client.wait_for_token():
            if self._pin_reset_pending:
                self._pin_reset_pending = False
                self.auth.clear()
            await self.sync()
        else:
            self._pin_reset_pending = False
            self.message = "Timed out waiting for the token; press Get Token again"
            log.warning(self.message)

    # ----- setup from the web UI (the add-on has no other way to receive files) -----

    def save_keys(self, text: str) -> int:
        """Store a midea-devices.json (midea-local cache format, or a bare list of entries). Returns entry count."""
        data = json.loads(text)
        entries = data.get("devices") if isinstance(data, dict) else data
        if not isinstance(entries, list) or not entries:
            raise ValueError('expected {"devices": [{"device_id", "token", "key"}, ...]}')
        for entry in entries:
            if not all(k in entry for k in ("device_id", "token", "key")):
                raise ValueError("every entry needs device_id, token and key")
        path = self.cfg.midea.keys_file or (self.cfg.data_dir / "midea-devices.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"devices": entries}, indent=2))
        try:
            path.chmod(0o600)
        except OSError:
            pass
        self.cfg.midea.keys_file = path
        log.info("Saved Midea keys for %d device(s) to %s", len(entries), path)
        return len(entries)

    def save_config(self, text: str) -> None:
        """Store config.yaml and re-read the sections that can change without a restart."""
        import yaml

        from bridge.config import load

        parsed = yaml.safe_load(text) if text.strip() else {}
        if parsed is not None and not isinstance(parsed, dict):
            raise ValueError("config must be a YAML mapping")
        path = self.cfg.data_dir / "config.yaml"
        path.write_text(text)
        fresh = load(str(path))
        self.cfg.midea = fresh.midea
        self.cfg.cards = fresh.cards
        log.info("Saved config to %s", path)

    async def reload_midea(self) -> tuple[bool, str]:
        """Drop every Midea device and set them up again (after keys or config changed)."""
        assert self.registry
        for dev in self._devices:
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass
        for ep in [ep for ep in self.registry.endpoints.values() if getattr(ep, "device", None) is not None]:
            self.registry.remove(ep.third_serial)
        self._devices = []
        if self.cfg.midea.enabled:
            await self._setup_midea()
        count = len(self.registry.endpoints)
        if self.client and self.client.token:
            ok, message = await self.sync()
            return ok, f"{count} endpoint(s) set up; {message}"
        self.message = f"{count} endpoint(s) set up; press Get Token to register them with the gateway"
        return True, self.message

    def status(self) -> dict[str, Any]:
        assert self.client and self.registry
        keys_file = self.cfg.midea.keys_file
        return {
            "version": __version__,
            "message": self.message,
            "auth": {"pin_set": self.auth.pin_set, "pin_reset_pending": self._pin_reset_pending},
            "setup": {
                "keys_file": str(keys_file) if keys_file else None,
                "keys_present": bool(keys_file and keys_file.is_file()),
                "config_file": str(self.cfg.data_dir / "config.yaml"),
                "config_present": (self.cfg.data_dir / "config.yaml").is_file(),
                "appliances": len(self._devices),
            },
            "cube": {
                "host": self.client.host,
                "service_address": self.registry.service_address,
                "token_valid": self.client.token_valid,
                "has_token": bool(self.client.token),
                "waiting_for_token": bool(self._token_task and not self._token_task.done()),
                "last_error": self.client.last_error or self.registry.last_sync_error,
                "synced": self.registry.synced,
            },
            "endpoints": self.registry.status(),
            "recorder": self.recorder.info() if self.recorder is not None else {"recorder": False},
            "solar": self.solar.status() if self.solar is not None else None,
            "deco": self.deco.status() if self.deco is not None else None,
            "room_control": self.room.view() if self.room is not None else None,
            "homeconnect": self.homeconnect.status() if self.homeconnect is not None else None,
            "thinq": self.thinq.status() if self.thinq is not None else None,
            "tv": self.tv.status() if self.tv is not None else None,
        }

    async def debug_query(self, device_id: int, body_type: int) -> str:
        """Send a raw read-only query with the given body type to a Midea device (protocol exploration).

        The reply, if any, shows up in the log as a `process message <hex>` line for that device.
        """
        from midealocal.devices.c3.message import MessageQuery
        from midealocal.message import ListTypes

        device = next((d for d in self._devices if d.device_id == device_id), None)
        if device is None:
            raise ValueError(f"no device {device_id}")
        cmd = MessageQuery(device._message_protocol_version, ListTypes(body_type))  # noqa: SLF001
        await asyncio.get_running_loop().run_in_executor(None, device.build_send, cmd)
        return f"sent query body_type=0x{body_type:02X} to {device.name}"

    def raw_attributes(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for dev in self._devices:
            out[f"{dev.name} ({dev.device_type.name} {dev.device_id})"] = {
                "model": dev.model,
                "available": dev.available,
                "attributes": dict(dev.attributes),
            }
        return out

    # ----- Midea -----------------------------------------------------------------

    async def _setup_midea(self) -> None:
        from bridge.midea import make_endpoints
        from bridge.midea.common import build_device, connect_device, discover_devices, load_keys, type_name

        assert self.registry
        cfg = self.cfg.midea
        loop = asyncio.get_running_loop()

        keys: dict[int, tuple[str, str]] = {}
        if cfg.keys_file and cfg.keys_file.is_file():
            keys = load_keys(cfg.keys_file)
            log.info("Loaded Midea keys for %d device(s) from %s", len(keys), cfg.keys_file)
        else:
            log.error("Midea key file not found at %s; run `midealocal discover` with your account once and copy midea-devices.json there", cfg.keys_file)

        infos: dict[int, dict[str, Any]] = {}
        if cfg.discover:
            log.info("Discovering Midea devices on the LAN...")
            infos = await loop.run_in_executor(None, discover_devices)
        for static in cfg.devices:
            if static.device_id not in infos and static.ip:
                infos.update(await loop.run_in_executor(None, discover_devices, [static.ip]))
        log.info("Midea discovery found %d device(s)", len(infos))

        # A unit that missed one discovery broadcast must not vanish from the gateway: fall back to
        # what we saw last time and let the device thread keep retrying the connection.
        seen_file = self.cfg.data_dir / "midea-seen.json"
        seen: dict[str, dict[str, Any]] = {}
        try:
            seen = json.loads(seen_file.read_text())
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read %s: %s", seen_file, exc)
        for device_id, info in list(seen.items()):
            did = int(device_id)
            if did in infos or did not in keys:
                continue
            retry = await loop.run_in_executor(None, discover_devices, [info.get("ip_address")]) if info.get("ip_address") else {}
            if did in retry:
                infos[did] = retry[did]
                log.info("Midea %s answered a targeted probe at its last address", device_id)
            else:
                infos[did] = dict(info)
                log.warning("Midea %s did not answer discovery; using its last known address %s", device_id, info.get("ip_address"))
        for did, info in infos.items():
            entry = {k: v for k, v in info.items() if isinstance(v, (str, int, float, bool)) or v is None}
            previous = seen.get(str(did)) or {}
            if previous.get("last_attributes"):
                entry["last_attributes"] = previous["last_attributes"]  # keep the pushed values across runs
            seen[str(did)] = entry
        try:
            seen_file.write_text(json.dumps(seen, indent=2))
        except OSError as exc:
            log.warning("Could not write %s: %s", seen_file, exc)

        for device_id, info in infos.items():
            tk = keys.get(device_id)
            label = f"{type_name(info)} {device_id} at {info.get('ip_address')}"
            if not tk:
                log.warning("No token/key for Midea %s; skipping", label)
                continue
            override = cfg.device_config(device_id)
            name = (override.name if override and override.name else None) or f"Midea {type_name(info)} {info.get('model') or device_id}"
            device = build_device(info, tk[0], tk[1], name)
            if device is None:
                log.info("Unsupported Midea device type for %s; skipping", label)
                continue
            online = await loop.run_in_executor(None, connect_device, device)
            # Values the unit only pushes on its own schedule (hourly energy report): start from the
            # last ones we saw so the dependent endpoints exist right away instead of an hour later.
            for key, value in (seen.get(str(device_id), {}).get("last_attributes") or {}).items():
                if device.attributes.get(key) is None:
                    device._attributes[key] = value  # noqa: SLF001
            endpoints = make_endpoints(device, name)
            if not endpoints:
                log.info("No endpoints produced for %s", label)
                continue
            for ep in endpoints:
                ep.online = online
                self._attach_energy(ep)
                self.registry.add(ep)
            # Some data only arrives later (pushed energy reports, late sensors): grow the endpoint set as it does.
            device.register_update(lambda status, dev=device, nm=name: self._schedule_late_endpoints(dev, nm))
            device.open()  # background thread: keeps the socket alive and polls status
            self._devices.append(device)
            log.info("Midea %s ready as '%s' (%s)", label, name, "online" if online else "offline, will retry")

    def _schedule_late_endpoints(self, device: Any, name: str) -> None:
        # Called from the device thread.
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._add_late_endpoints(device, name)))
        except RuntimeError:
            pass

    async def _add_late_endpoints(self, device: Any, name: str) -> None:
        from bridge.midea import make_endpoints

        assert self.registry
        if self._late_sync_running:
            return
        new = make_endpoints(device, name, existing=set(self.registry.endpoints))
        # Existing endpoints whose energy counter has just started reporting need the capability added too.
        gained_energy = [
            ep for ep in self.registry.endpoints.values()
            if getattr(ep, "device", None) is device and self._attach_energy(ep)
        ]
        if not new and not gained_energy:
            return
        self._late_sync_running = True
        try:
            for ep in new:
                ep.online = bool(device.available)
                self._attach_energy(ep)
                self.registry.add(ep)
                log.info("Endpoint created from data that arrived after startup: %s", ep.name)
            if self.client and self.client.token:
                await self.sync()
        finally:
            self._late_sync_running = False


def _local_ip_towards(host: str) -> str:
    """The local interface address used to reach `host` (no packets are sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 80))
        return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
    finally:
        s.close()
