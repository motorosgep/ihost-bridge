"""Appliances and the TV against small fakes of the makers' servers.   python -m unittest discover tests"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from bridge.appliances.homeconnect import HomeConnect
from bridge.appliances.model import ApplianceError
from bridge.appliances.thinq import Thinq, region
from bridge.webos.service import Tv, TvError


async def until(check, seconds: float = 5.0) -> None:  # noqa: ANN001
    end = time.monotonic() + seconds
    while not check():
        if time.monotonic() > end:
            raise AssertionError("gave up waiting")
        await asyncio.sleep(0.02)


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.session = aiohttp.ClientSession()
        self.stop = asyncio.Event()
        self.tasks: list[asyncio.Task] = []
        self.runners: list[web.AppRunner] = []

    async def asyncTearDown(self) -> None:
        self.stop.set()
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.session.close()
        for r in self.runners:
            await r.cleanup()
        self._tmp.cleanup()

    async def serve(self, routes: list[web.RouteDef], port: int = 0) -> str:
        app = web.Application()
        app.add_routes(routes)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        self.runners.append(runner)
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    def start(self, provider: Any) -> None:
        self.tasks.append(asyncio.create_task(provider.run(self.stop)))


HA = "BOSCH-SPV4EMX24E-1"


class FakeHomeConnect:
    def __init__(self) -> None:
        self.approved = False
        self.refused = False
        self.calls: list[str] = []
        self.started: Any = None
        self.op = "Ready"
        self.stream: web.StreamResponse | None = None

    def routes(self) -> list[web.RouteDef]:
        b = f"/api/homeappliances/{HA}"
        return [
            web.post("/security/oauth/device_authorization", self.device), web.post("/security/oauth/token", self.token),
            web.get("/api/homeappliances", self.list), web.get("/api/homeappliances/events", self.events),
            web.get(b + "/status", self.status), web.get(b + "/settings", self.settings), web.get(b + "/programs/selected", self.selected),
            web.get(b + "/programs/active", self.active), web.put(b + "/programs/active", self.begin), web.delete(b + "/programs/active", self.end),
        ]

    async def device(self, r: web.Request) -> web.Response:
        if (await r.post())["client_id"] == "typo":
            return web.json_response({"error": "unauthorized_client", "error_description": "client not known"}, status=400)
        return web.json_response({"device_code": "dc", "user_code": "ABCD", "verification_uri": "https://x/", "verification_uri_complete": "https://x/?c=ABCD", "expires_in": 60, "interval": 1})

    async def token(self, r: web.Request) -> web.Response:
        form = await r.post()
        if form["grant_type"] == "device_code" and not self.approved:
            return web.json_response({"error": "authorization_pending"}, status=400)
        if form["grant_type"] == "refresh_token" and self.refused:
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response({"access_token": "at", "refresh_token": "rt2", "expires_in": 86400})

    def ok(self, r: web.Request, data: Any) -> web.Response:
        assert r.headers["Authorization"] == "Bearer at"
        self.calls.append(f"{r.method} {r.path.rsplit('/', 1)[-1]}")
        return web.json_response({"data": data})

    async def list(self, r: web.Request) -> web.Response:
        return self.ok(r, {"homeappliances": [
            {"haId": HA, "name": "Dishwasher", "type": "Dishwasher", "brand": "BOSCH", "vib": "SPV4EMX24E", "connected": True},
            {"haId": "X", "name": "Hob", "type": "Hob", "brand": "BOSCH", "vib": "H", "connected": True}]})

    async def status(self, r: web.Request) -> web.Response:
        return self.ok(r, {"status": [
            {"key": "BSH.Common.Status.OperationState", "value": f"BSH.Common.EnumType.OperationState.{self.op}"},
            {"key": "BSH.Common.Status.DoorState", "value": "BSH.Common.EnumType.DoorState.Closed"},
            {"key": "BSH.Common.Status.RemoteControlStartAllowed", "value": True}]})

    async def settings(self, r: web.Request) -> web.Response:
        return self.ok(r, {"settings": [{"key": "BSH.Common.Setting.PowerState", "value": "BSH.Common.EnumType.PowerState.On"}]})

    async def selected(self, r: web.Request) -> web.Response:
        return self.ok(r, {"key": "Dishcare.Dishwasher.Program.Eco50", "options": [
            {"key": "Dishcare.Dishwasher.Option.HalfLoad", "value": True}, {"key": "BSH.Common.Option.RemainingProgramTime", "value": 9000}]})

    async def active(self, r: web.Request) -> web.Response:
        return self.ok(r, {"key": "Dishcare.Dishwasher.Program.Eco50", "options": [{"key": "BSH.Common.Option.RemainingProgramTime", "value": 3600}]})

    async def begin(self, r: web.Request) -> web.Response:
        self.started = await r.json()
        return web.Response(status=204)

    async def end(self, r: web.Request) -> web.Response:
        self.calls.append("stopped")
        return web.Response(status=204)

    async def events(self, r: web.Request) -> web.StreamResponse:
        self.stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await self.stream.prepare(r)
        await self.stream.write(b"event: KEEP-ALIVE\ndata:\n\n")
        await asyncio.sleep(3600)
        return self.stream

    async def send(self, kind: str, items: list[tuple[str, Any]]) -> None:
        assert self.stream is not None
        data = json.dumps({"haId": HA, "items": [{"key": k, "value": v, "timestamp": 1} for k, v in items]})
        await self.stream.write(f"event: {kind}\r\ndata: {data}\r\nid: {HA}\r\n\r\n".encode())


class HomeConnectTest(Base):
    async def signed_in(self) -> tuple[FakeHomeConnect, HomeConnect]:
        fake = FakeHomeConnect()
        fake.approved = True
        maker = HomeConnect(self.session, self.dir, await self.serve(fake.routes()))
        maker.settings = {"client_id": "id", "client_secret": "s", "refresh_token": "rt"}
        return fake, maker

    async def test_device_sign_in(self) -> None:
        fake = FakeHomeConnect()
        maker = HomeConnect(self.session, self.dir, await self.serve(fake.routes()))
        self.start(maker)
        await maker.setup({"client_id": "id", "client_secret": "s"})
        self.assertEqual(maker.status()["sign_in"], {"url": "https://x/?c=ABCD", "code": "ABCD"})
        await asyncio.sleep(1.2)
        self.assertFalse(maker.signed_in)
        fake.approved = True
        await until(lambda: maker.appliances())
        self.assertIsNone(maker.status()["sign_in"])
        self.assertNotIn("secret", json.dumps(maker.status()))
        self.assertEqual(maker.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(HomeConnect(self.session, self.dir).settings["refresh_token"], "rt2")

    async def test_typo_keeps_the_working_sign_in(self) -> None:
        _, maker = await self.signed_in()
        with self.assertRaises(ValueError):
            await maker.setup({"client_id": "typo"})
        self.assertTrue(maker.signed_in)

    async def test_follows_a_wash(self) -> None:
        fake, maker = await self.signed_in()
        self.start(maker)
        await until(lambda: maker.appliances() and maker.appliances()[0].program)
        a = maker.appliances()[0]
        self.assertEqual(len(maker.appliances()), 1)  # the hob is left out
        self.assertEqual((a.kind, a.state, a.program, a.door, a.actions, a.ends_at), ("dishwasher", "ready", "Eco 50", "closed", ["start"], None))
        await maker.act(HA, "start", {})
        self.assertEqual(fake.started, {"data": {"key": "Dishcare.Dishwasher.Program.Eco50", "options": [{"key": "Dishcare.Dishwasher.Option.HalfLoad", "value": True}]}})
        before = len(fake.calls)
        await fake.send("STATUS", [("BSH.Common.Status.OperationState", "BSH.Common.EnumType.OperationState.Run")])
        await fake.send("NOTIFY", [("BSH.Common.Root.ActiveProgram", "Dishcare.Dishwasher.Program.Eco50"), ("BSH.Common.Option.RemainingProgramTime", 5400), ("BSH.Common.Option.ProgramProgress", 10)])
        await until(lambda: maker.appliances()[0].progress == 10)
        a = maker.appliances()[0]
        self.assertEqual((a.state, a.actions), ("running", ["stop"]))
        self.assertAlmostEqual(a.ends_at, time.time() + 5400, delta=5)
        self.assertEqual(len(fake.calls), before)  # following costs no requests
        await fake.send("EVENT", [("Dishcare.Dishwasher.Event.SaltNearlyEmpty", "BSH.Common.EnumType.EventPresentState.Present")])
        await fake.send("STATUS", [("BSH.Common.Status.OperationState", "BSH.Common.EnumType.OperationState.Finished")])
        await until(lambda: maker.appliances()[0].state == "finished")
        a = maker.appliances()[0]
        self.assertEqual((a.ends_at, a.progress, a.notices), (None, None, ["Salt is low"]))
        await fake.send("DISCONNECTED", [])
        await until(lambda: not maker.appliances()[0].online)
        with self.assertRaises(ApplianceError):
            await maker.act(HA, "start", {})

    async def test_idle_machine_is_not_asked_for_an_active_program(self) -> None:
        fake, maker = await self.signed_in()
        self.start(maker)
        await until(lambda: maker.appliances() and maker.appliances()[0].program)
        self.assertNotIn("GET active", fake.calls)

    async def test_ended_sign_in_asks_for_a_new_one(self) -> None:
        fake, maker = await self.signed_in()
        fake.refused = True
        self.start(maker)
        await until(lambda: maker.error)
        self.assertIn("sign in again", maker.error)
        self.assertFalse(maker.signed_in)

    async def test_rate_limit_waits_as_told(self) -> None:
        async def limited(_r: web.Request) -> web.Response:
            hits.append(1)
            return web.Response(status=429, headers={"Retry-After": "7200"})

        hits: list[int] = []
        maker = HomeConnect(self.session, self.dir, await self.serve([web.post("/security/oauth/token", limited)]))
        maker.settings = {"client_id": "id", "refresh_token": "rt"}
        self.start(maker)
        await until(lambda: maker.error)
        self.assertIn("120 min", maker.error)
        await asyncio.sleep(0.3)
        self.assertEqual(len(hits), 1)
        self.assertTrue(maker.signed_in)


FRIDGE_PROFILE = {"property": {"temperatureInUnits": [{"locationName": "FRIDGE", "unit": "C", "targetTemperatureC": {"type": "range", "mode": ["r", "w"], "value": {"r": {"min": 1, "max": 7, "step": 1}, "w": {"min": 1, "max": 7, "step": 1}}}}]}}
OPS = lambda key: {"property": {"operation": {key: {"type": "enum", "mode": ["w"], "value": {"w": ["START", "STOP", "POWER_OFF"]}}}}}  # noqa: E731


class FakeThinq:
    def __init__(self) -> None:
        self.control: list[Any] = []
        self.fail: dict[str, Any] | None = None
        self.states: dict[str, Any] = {
            "f": {"doorStatus": [{"locationName": "MAIN", "doorState": "CLOSE"}], "temperatureInUnits": [{"locationName": "FRIDGE", "targetTemperatureC": 3, "targetTemperatureF": 37, "unit": "C"}, {"locationName": "FREEZER", "targetTemperatureC": -18, "unit": "C"}]},
            "t": {
                "washer": {"runState": {"currentState": "RINSING"}, "remoteControlEnable": {"remoteControlEnabled": True}, "timer": {"remainHour": 0, "remainMinute": 30, "totalHour": 1, "totalMinute": 0}},
                "dryer": {"runState": {"currentState": "POWER_OFF"}, "remoteControlEnable": {"remoteControlEnabled": False}},
            },
            "w": [{"location": {"locationName": "MAIN"}, "runState": {"currentState": "INITIAL"}, "remoteControlEnable": {"remoteControlEnabled": True}}],
        }

    def routes(self) -> list[web.RouteDef]:
        return [web.get("/devices", self.list), web.get("/devices/{id}/profile", self.profile), web.get("/devices/{id}/state", self.state), web.post("/devices/{id}/control", self.act)]

    def answer(self, r: web.Request, data: Any) -> web.Response:
        if r.headers["Authorization"] != "Bearer pat":
            return web.json_response({"error": {"code": "1218", "message": "bad token"}}, status=401)
        assert r.headers["x-country"] == "HU" and r.headers["x-client-id"] and r.headers["x-message-id"]
        if self.fail:
            return web.json_response({"error": self.fail}, status=400)
        return web.json_response({"response": data})

    async def list(self, r: web.Request) -> web.Response:
        d = lambda i, t, n: {"deviceId": i, "deviceInfo": {"deviceType": t, "alias": n, "modelName": "M", "reportable": True}}  # noqa: E731
        return self.answer(r, [d("f", "DEVICE_REFRIGERATOR", "Fridge"), d("t", "DEVICE_WASHTOWER", "WashTower"), d("w", "DEVICE_WASHER", "Washer"), d("z", "DEVICE_OVEN", "Oven")])

    async def profile(self, r: web.Request) -> web.Response:
        i = r.match_info["id"]
        return self.answer(r, FRIDGE_PROFILE if i == "f" else {"washer": OPS("washerOperationMode"), "dryer": OPS("dryerOperationMode")} if i == "t" else {"property": [OPS("washerOperationMode")["property"]]})

    async def state(self, r: web.Request) -> web.Response:
        return self.answer(r, self.states[r.match_info["id"]])

    async def act(self, r: web.Request) -> web.Response:
        self.control.append(await r.json())
        return self.answer(r, {})


class ThinqTest(Base):
    async def connected(self) -> tuple[FakeThinq, Thinq]:
        fake = FakeThinq()
        maker = Thinq(self.session, self.dir, await self.serve(fake.routes()))
        message = await maker.setup({"token": "pat", "country": "hu"})
        self.assertEqual(message, "connected: Fridge, WashTower washer, WashTower dryer, Washer")
        await maker.tick()
        return fake, maker

    async def test_reads_every_shape(self) -> None:
        _, maker = await self.connected()
        by = {a.id: a for a in maker.appliances()}
        self.assertEqual([(t.zone, t.target, t.minimum, t.maximum) for t in by["f"].temperatures], [("fridge", 3, 1, 7), ("freezer", -18, None, None)])
        self.assertEqual(by["f"].door, "closed")
        w = by["t:washer"]
        self.assertEqual((w.state, w.phase, w.progress, w.actions), ("running", "Rinsing", 50, ["stop"]))
        self.assertAlmostEqual(w.ends_at, time.time() + 1800, delta=5)
        self.assertEqual((by["t:dryer"].state, by["t:dryer"].actions, by["t:dryer"].ends_at), ("off", [], None))
        self.assertEqual((by["w"].state, by["w"].actions), ("ready", ["start"]))

    async def test_commands(self) -> None:
        fake, maker = await self.connected()
        await maker.act("t:washer", "stop", {})
        await maker.act("w", "start", {})
        await maker.act("f", "temperature", {"zone": "fridge", "value": 5})
        self.assertEqual(fake.control, [
            {"washer": {"operation": {"washerOperationMode": "STOP"}}},
            {"location": {"locationName": "MAIN"}, "operation": {"washerOperationMode": "START"}},
            {"temperatureInUnits": {"locationName": "FRIDGE", "targetTemperatureC": 5, "unit": "C"}}])
        for zone, value in (("fridge", 20), ("fridge", True), ("fridge", "5")):
            with self.assertRaises(ValueError):
                await maker.act("f", "temperature", {"zone": zone, "value": value})
        with self.assertRaises(ApplianceError):
            await maker.act("f", "temperature", {"zone": "freezer", "value": -20})
        with self.assertRaises(ApplianceError):
            await maker.act("t:dryer", "start", {})
        self.assertEqual(len(fake.control), 3)

    async def test_wrong_token_keeps_the_working_one(self) -> None:
        _, maker = await self.connected()
        with self.assertRaisesRegex(ValueError, "does not accept"):
            await maker.setup({"token": "typo", "country": "HU"})
        self.assertEqual(maker.settings["token"], "pat")
        self.assertNotIn("pat", json.dumps(maker.status()))

    async def test_unplugged_machine_goes_offline_alone(self) -> None:
        fake, maker = await self.connected()
        fake.fail = {"code": "1222", "message": "Not connected device"}
        maker._due.clear()
        await maker.tick()
        self.assertTrue(all(not a.online and not a.actions for a in maker.appliances()))
        self.assertIsNone(maker.error)

    def test_regions(self) -> None:
        self.assertEqual([region(c) for c in ("HU", "US", "KR")], ["eic", "aic", "kic"])


class FakeTv:
    """Speaks enough webOS for the real client library."""

    def __init__(self, accept: bool = True) -> None:
        self.accept = accept
        self.asked = False
        self.subs: dict[str, tuple[web.WebSocketResponse, Any]] = {}
        self.sent: list[tuple[str, Any]] = []
        self.data: dict[str, dict[str, Any]] = {
            "system/getSystemInfo": {"modelName": "OLED55C1"},
            "com.webos.service.update/getCurrentSWInformation": {},
            "com.webos.service.connectionmanager/getinfo": {"wiredInfo": {"macAddress": "aa:bb:cc:dd:ee:01"}, "wifiInfo": {"macAddress": "aa:bb:cc:dd:ee:02"}},
            "com.webos.service.networkinput/getPointerInputSocket": {"socketPath": "ws://127.0.0.1:3000/input"},
            "com.webos.service.tvpower/power/getPowerState": {"state": "Active"},
            "com.webos.applicationManager/getForegroundAppInfo": {"appId": "com.webos.app.hdmi1"},
            "audio/getStatus": {"mute": False},
            "audio/getVolume": {"volumeStatus": {"volume": 12}},
            "com.webos.applicationManager/listLaunchPoints": {"launchPoints": [{"id": "netflix", "title": "Netflix"}, {"id": "com.webos.app.hdmi1", "title": "HDMI 1"}]},
            "tv/getExternalInputList": {"devices": [{"id": "HDMI_1", "appId": "com.webos.app.hdmi1", "label": "Streamer", "connected": True}]},
        }

    async def socket(self, r: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(r)
        async for msg in ws:
            if r.path == "/input":
                continue
            m = json.loads(msg.data)
            uri = str(m.get("uri", "")).removeprefix("ssap://")
            if m["type"] == "hello":
                await ws.send_json({"id": m["id"], "type": "hello", "payload": {}})
            elif m["type"] == "register":
                if m["payload"].get("client-key") != "key1":
                    self.asked = True
                    await ws.send_json({"id": m.get("id"), "type": "response", "payload": {"pairingType": "PROMPT"}})
                    if not self.accept:
                        await ws.send_json({"id": m.get("id"), "type": "error", "error": "403 cancelled", "payload": {}})
                        continue
                await ws.send_json({"id": m.get("id"), "type": "registered", "payload": {"client-key": "key1"}})
            elif uri in self.data:
                if m["type"] == "subscribe":
                    self.subs[uri] = (ws, m["id"])
                await ws.send_json({"id": m["id"], "type": "response", "payload": {"returnValue": True, **self.data[uri]}})
            elif m["type"] == "subscribe" or uri.startswith("tv/get"):
                await ws.send_json({"id": m["id"], "type": "error", "error": "404 no such service or method", "payload": {}})
            else:
                self.sent.append((uri, m.get("payload")))
                await ws.send_json({"id": m["id"], "type": "response", "payload": {"returnValue": True}})
        return ws

    async def push(self, uri: str, payload: dict[str, Any]) -> None:
        ws, ident = self.subs[uri]
        self.data[uri] = payload
        await ws.send_json({"id": ident, "type": "response", "payload": {"returnValue": True, **payload}})


class TvTest(Base):
    async def paired(self) -> tuple[FakeTv, Tv]:
        fake = FakeTv()
        await self.serve([web.get("/", fake.socket), web.get("/input", fake.socket)], 3000)
        tv = Tv(self.dir)
        self.start(tv)
        await tv.setup({"host": "127.0.0.1", "name": "Living room TV"})
        await until(lambda: tv.on)
        return fake, tv

    async def test_pair_follow_and_control(self) -> None:
        fake, tv = await self.paired()
        self.assertTrue(fake.asked)
        view = tv.view()
        self.assertEqual((view["volume"], view["showing"], view["model"], view["can_wake"]), (12, "Streamer", "OLED55C1", True))
        self.assertEqual([a["id"] for a in view["apps"]], ["netflix"])
        self.assertNotIn("key1", json.dumps([view, tv.status()]))
        seen: list[Any] = []
        tv.endpoint.add_state_listener(lambda ep: seen.append(ep.state()["power"]["powerState"]))
        await tv.command({"volume": 20})
        await tv.command({"mute": True})
        await tv.command({"app": "netflix"})
        await tv.command({"input": "HDMI_1"})
        self.assertEqual([u for u, _ in fake.sent], ["audio/setVolume", "audio/setMute", "system.launcher/launch", "tv/switchInput"])
        for bad in ({"volume": 101}, {"app": "nope"}, {"power": "on"}, {}, {"volume": 1, "mute": True}):
            with self.assertRaises(ValueError):
                await tv.command(bad)
        await tv.endpoint.apply({"power": {"powerState": "off"}})
        await until(lambda: fake.sent[-1][0] == "system/turnOff")  # sent without waiting for an answer
        await fake.push("com.webos.service.tvpower/power/getPowerState", {"state": "Active Standby"})
        await until(lambda: not tv.on)
        self.assertEqual(seen[-1], "off")
        with self.assertRaises(TvError):
            await tv.command({"volume": 5})

    async def test_comes_back_without_asking_again(self) -> None:
        fake, tv = await self.paired()
        fake.asked = False
        again = Tv(self.dir)
        self.assertEqual(again.endpoint.third_serial, tv.endpoint.third_serial)
        self.start(again)
        await until(lambda: again.on)
        self.assertFalse(fake.asked)

    async def test_refused_on_the_tv(self) -> None:
        fake = FakeTv(accept=False)
        await self.serve([web.get("/", fake.socket), web.get("/input", fake.socket)], 3000)
        tv = Tv(self.dir)
        await tv.setup({"host": "127.0.0.1"})
        await until(lambda: not tv.pairing)
        self.assertIn("did not accept", tv.error)
        self.assertFalse(tv.configured)
        self.assertFalse(tv.file.exists())

    async def test_switch_on_sends_wake_on_lan(self) -> None:
        woken: list[Any] = []

        class Sleeping:
            def __init__(self, *_a: Any) -> None: ...
            def is_connected(self) -> bool: return False
            async def turn_on(self, macs: Any) -> None: woken.append(macs)
            async def disconnect(self) -> None: ...

        (self.dir / "tv.json").write_text(json.dumps({"host": "h", "key": "k", "macs": ["aa:bb:cc:dd:ee:01"], "id": "x"}))
        tv = Tv(self.dir, Sleeping)
        await tv.endpoint.apply({"power": {"powerState": "on"}})
        self.assertEqual(woken, [["aa:bb:cc:dd:ee:01"]])
        self.assertTrue(tv.view()["starting"])
        self.assertTrue(tv.endpoint.online)


if __name__ == "__main__":
    unittest.main()
