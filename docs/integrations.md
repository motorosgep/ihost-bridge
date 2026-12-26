# Integration notes

What each wished-for device needs, what it can become on the iHost, and what
Butter would show. Written 2026-10-20 after checking the vendors' APIs and the
open-source projects that already speak to them. Effort is a rough size for the
bridge plus Butter: S is an evening, M a few evenings, L a week or more.

The iHost's Open API knows 18 device categories (plug, switch, light, curtain,
the sensors, button, camera, fan, air conditioner, thermostat and so on). There
is no category for a vacuum, a dishwasher, a fridge, a washing machine or a
doorbell, so those appliances become a set of sensors and switches on the hub,
and Butter gets a purpose-built card fed by the bridge directly.

| Device | Route | Local? | Effort | Blocked on |
| --- | --- | --- | --- | --- |
| Sonoff Wi-Fi switch | eWeLink Smart Home add-on, already installed | LAN control | none | your eWeLink sign-in in the add-on |
| TP-Link Deco | Deco's own web API | yes | built (0.4.0) | presence phones still to choose |
| Tado thermostat | HomeKit over the Tado bridge (V3+) | yes | M | model, and the bridge not paired with Apple Home |
| Bosch dishwasher | Home Connect cloud API | no | built (0.7.0), untested on a real machine | a Home Connect developer app |
| LG TV | webOS on the LAN | yes | built (0.7.0), untested on a real TV | the TV switched on, and Accept pressed on it once |
| LG fridge + WashTower | ThinQ Connect cloud API | no | built (0.7.0), untested on real machines | your ThinQ personal access token |
| Dreame D20 | Dreamehome cloud protocol | no | M–L | Dreamehome username and password |
| SwitchBot video doorbell | RTSP on the LAN for video; local events experimental | yes | M | camera account set in the SwitchBot app, a test of the stream |

## Sonoff Wi-Fi switch

No code. CoolKit's eWeLink Smart Home add-on is installed on the iHost; sign in
to its web UI with your eWeLink account and press Sync on the device. Only
models with LAN control work, and a few people report "Failed to control" on
some devices. Once synced it is an ordinary hub device for Butter.

## TP-Link Deco

**Built in 0.4.0:** the mesh reader and fixed-address reservations (see the
README); Butter has a Network tab. 0.4.0 also put an "Internet" contact sensor on
the iHost; 0.4.1 dropped it (a door sensor reading open/closed was confusing, and
nobody automates on it) and deletes it from the iHost on the next sync. 0.4.1
also tried an internet speed test run from the iHost; the iHost's Ethernet port
is 10/100, so it could never read more than about 94 Mbit/s, and 0.4.2 replaced
it with a traffic history from the Deco's per-device rates. The Deco's own
speed test runs through TP-Link's cloud and is not readable locally. Presence sensors per
phone, blocking and a guest Wi-Fi switch are not built yet.

**Verified:** the Deco's LAN address answers the legacy RSA login endpoints
(`/cgi-bin/luci/;stok=/login?form=keys` and `form=auth`), which is the flow the
existing integrations use. Some 2026 firmware builds replaced that flow and
break those integrations; yours has not.

**Library:** `tplink-deco-api` on PyPI (needs Python 3.14+; the bridge image
would move to it). It returns the client list (name, MAC, IP, online, band),
the Deco units (model, firmware), CPU and memory, WAN status, and it can block
clients and add, change or remove fixed-IP reservations.

**On the hub:** chosen clients (phones) as presence sensors, category
`motionSensor`, `detect` true while the phone is on the Wi-Fi. iHost scenes can
then react to arriving and leaving.

**In Butter:** a network screen from the bridge's API: who is online, on which
Deco, which band, internet status. Plus one button that reserves fixed IPs for
the hub, the Midea units and the lamp, which ends the address-change problem for
good.

**Needs:** the Deco admin password, pasted into the bridge's Setup page.

## Tado thermostat

The cloud API is the wrong route. Since 2025 it uses an OAuth device-code
login and, per Tado's own support page, a base quota of 100 requests a day,
raised to 20,000 only with an Auto-Assist subscription. One zone polled every
quarter hour already eats the free quota.

**V3+ (Internet Bridge):** the bridge is a HomeKit accessory. A HomeKit
controller on the LAN gets the zones as thermostats with no cloud and no
quota, which is how Home Assistant users run Tado offline. The bridge accepts
exactly one HomeKit controller, so this only works if it is not paired with
Apple Home (or you are willing to unpair it). Pairing uses the code printed on
the bridge. Hot water is not exposed over HomeKit. Library: `aiohomekit`.

**Tado X:** Thread and Matter instead of HomeKit. The iHost has no Matter
controller and running one inside the bridge is a large job, so X would be
cloud-only, which is not worth building at 100 requests a day.

**On the hub:** `thermostat` with temperature, humidity, target setpoint and
mode, the same mapping the Midea heat pump already uses, so Butter needs no
new UI.

**Needs:** which Tado it is, and whether the bridge is already paired with
Apple Home.

## Bosch dishwasher

**Official route:** the Home Connect cloud API. You register a developer
application at developer.home-connect.com with your Home Connect account and
get a client id and secret; the bridge then authorises once (the API offers an
authorisation-code flow and a device flow) and keeps the refresh token. Limits
are 1,000 requests per day and 50 per minute per user, which is plenty for one
appliance because state changes arrive on a server-sent event stream, so the
bridge does not poll.

**What it gives:** power state, door, selected and active program, remaining
time, progress, and program start if Remote Start is enabled on the machine.

**Local route, for later:** the `hcpy` project speaks to the dishwasher
directly over a TLS-PSK WebSocket after a one-time cloud download of the
appliance's keys. It calls itself "very, very beta". Worth revisiting if the
cloud route proves limiting; not a first choice.

**On the hub:** little. No category fits a dishwasher, so at most a contact-style
"running" sensor for scenes. The value is the card in Butter and a "done" notice.

**In Butter:** an appliance card (program, remaining time, door, progress) that
the LG WashTower will share.

**Seen on the LAN (2026-12-26):** SPV4EMX24E, announcing itself as
`_homeconnect._tcp` on port 443 with `tls=true`, the kind `hcpy` talks to.

**Limits, re-checked 2026-12-26:** 1,000 requests a day counts failures and
retries; an open event stream counts once. The device flow needs no redirect
address, which suits a bridge with only a LAN address. Access tokens last 24 h.

**Needs:** a Home Connect developer app's client id
and secret, pasted into Setup. The developer app's test account must be the
Home Connect account the dishwasher is in.

## LG TV

ThinQ Connect does not cover TVs. The TV has its own LAN interface (webOS), which
needs no cloud or token: the first connection shows a prompt on the TV, Accept
returns a key, and changes are pushed from then on.

**Library:** `aiowebostv` (Apache-2.0, kept by the Home Assistant team; 2.1.0 of
2026-12-25, Python 3.12+).

**What it gives:** power off, volume, mute, inputs, apps, playback. Switching on
is Wake-on-LAN and must be allowed in the TV's settings; wired is more reliable
than Wi-Fi.

**On the hub:** a `switch` for power, usable in scenes. **In Butter:** a TV card.

**Not verified:** no webOS TV answered discovery on 2026-12-26; it was probably
off. The model is still unknown.

## LG fridge and WashTower

**Built without the SDK:** `thinqconnect` needs `awscrt`, which has no build for the
iHost's 32-bit ARM, so `bridge/appliances/thinq.py` calls the HTTPS API itself and
asks once a minute while a machine runs (every three to five minutes otherwise)
instead of getting pushes.

The official ThinQ Connect cloud API with the `thinqconnect` Python SDK (1.0.15 of
2026-11-30, Python 3.10+), which has device types for the refrigerator and the
WashTower, including its washer and dryer halves. State changes arrive over MQTT
push; some older models report every five minutes only. Fridge: fridge and
freezer temperatures, door, express modes. WashTower: washer and dryer state,
cycle, remaining time; start only while the machine itself allows remote start.

**Needs:** a personal access token created at connect-pat.lgthinq.com with all
six scopes, and the two-letter country code of the ThinQ account.

## Dreame D20

Paired through the Dreame app, which switches the robot's local interface
off, so control has to go through Dreame's cloud. The MIT-licensed
`Tasshack/dreame-vacuum` project implements that protocol and can be ported
into the bridge. First version: start, pause, dock, state, battery and
consumables. Maps need the cloud's map pipeline and are out of scope at first.

**On the hub:** a `switch` (on = clean, off = dock) plus battery and a state
sensor.

**In Butter:** a vacuum card from the bridge's API.

**Needs:** Dreamehome username and password kept on the iHost, pasted into
Setup. Say if that is not acceptable; there is no other route for this model.

## SwitchBot video doorbell

**Changed 2026-12-26.** Earlier notes said there is no video outside SwitchBot's
app. That is true of the cloud API only. On the LAN:

- **Video:** with a "Camera Account" set in the SwitchBot app, the doorbell
  serves RTSP: `rtsp://<ip>:554/<MAC without colons>/live1`, digest login. A
  review reports this working in late 2025 (firmware 1.0). It sleeps to save its
  battery and streams only once woken by a press or motion, so there is no
  look-any-time view this way.
- **Press and motion:** RTSP/ONVIF does not report them. `ha-switchbot-doorbell-local`
  (MIT, experimental, two stars, tested on one kit) joins the indoor monitor as a
  second monitor and gets presses in about a second, motion, and video on demand.
  It needs a one-time key fetched over Bluetooth, and would have to be ported.
- **Cloud API v1.1:** press and motion by webhook only, which needs a relay SwitchBot
  can reach. The fallback if the local route fails.

**Hub or bridge?** The hub accepts RTSP cameras itself, so the first test needs no
code: add the URL on the hub and ring the bell.

**In Butter:** RTSP does not play in a browser or in Expo's video player on every
platform, so live view needs a converter or a native player. Unsized until the
stream has been seen to work.

**Not verified:** nothing here was tested on the doorbell itself, and SwitchBot's
own support page could not be read.

**Needs:** a Camera Account set in the SwitchBot app, and the doorbell's address.

## Suggested order

Revised 2026-12-26 (the Deco is built):

1. **LG TV.** Local, no account, one press on the TV.
2. **Bosch dishwasher** over the official cloud API, with the appliance card.
3. **LG fridge and WashTower**, on the same card, once the token exists.
4. **Doorbell**: try the RTSP address on the hub first; build only if that works.
5. **Tado**, if it is a V3+ that can take a HomeKit pairing.
6. **Dreame D20.**

## Sources

- Home Connect developer docs: https://developer.home-connect.com/
- hcpy, local Home Connect: https://github.com/osresearch/hcpy
- Tado REST API limits: https://support.tado.com/en/articles/12165739-limitation-for-rest-api-usage
- Tado V3+ bridge over HomeKit, one controller at a time: https://github.com/AmpScm/TadoLocal
- tplink-deco-api: https://github.com/roquerodrigo/tplink-deco-api
- Deco firmware login change: https://github.com/rhanekom/hass-tplink-deco-r4
- ThinQ Connect SDK: https://github.com/thinq-connect/pythinqconnect
- Dreame cloud and local notes: https://dv.tasshack.com/configuration/local
- SwitchBot API: https://github.com/OpenWonderLabs/SwitchBotAPI
- Doorbell webhook payloads: https://github.com/OpenWonderLabs/SwitchBotAPI/pull/509
- eWeLink CUBE Open API V2: https://ewelink.cc/ewelink-cube/introduce-open-api/document/
- aiowebostv: https://pypi.org/project/aiowebostv/
- LG webOS TV in Home Assistant (settings to allow): https://www.home-assistant.io/integrations/webostv/
- thinqconnect: https://pypi.org/project/thinqconnect/
- Home Connect limits and device flow: https://api-docs.home-connect.com/general/ and https://api-docs.home-connect.com/authorization/
- Doorbell RTSP, tested: https://smarthomescene.com/reviews/switchbot-smart-video-doorbell-review/
- Doorbell local protocol: https://github.com/pierluigizagaria/ha-switchbot-doorbell-local
