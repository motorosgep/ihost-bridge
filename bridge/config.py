"""Configuration: YAML file in the data directory, with environment overrides."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)


@dataclass
class CubeConfig:
    host: str = "ihost"
    app_name: str = "ihost-bridge"
    service_host: str | None = None
    public_host: str | None = None  # address browsers use for the bridge's UI cards
    port: int = 9900
    webhook_any_source: bool = False  # accept gateway directives from any address (if the gateway's own is not recognised)


@dataclass
class CardsConfig:
    heatpump: bool = False  # optional custom tile; the normal device cards are the default experience


@dataclass
class MideaDeviceConfig:
    device_id: int
    name: str | None = None
    ip: str | None = None


@dataclass
class MideaConfig:
    enabled: bool = True
    keys_file: Path | None = None
    discover: bool = True
    devices: list[MideaDeviceConfig] = field(default_factory=list)

    def device_config(self, device_id: int) -> MideaDeviceConfig | None:
        return next((d for d in self.devices if d.device_id == device_id), None)


@dataclass
class RecorderConfig:
    """History recorder for apps such as Butter: numeric readings from the gateway, kept in SQLite."""

    enabled: bool = True
    snapshot_interval: int = 900   # seconds between full device snapshots (keeps flat lines alive)
    retention_days: int = 400


@dataclass
class SolarConfig:
    """Huawei FusionSolar: a kiosk link for live figures, optionally a Northbound API account for history.
    The setup page stores the same settings in <data dir>/solar.json, which wins over these."""

    kiosk_url: str | None = None
    name: str | None = None        # device name on the gateway; default "Solar <plant name>"
    api_host: str | None = None    # default: the region's host, taken from the kiosk link
    api_user: str | None = None
    api_code: str | None = None
    station_code: str | None = None  # only needed when the API account reads several plants


@dataclass
class DecoConfig:
    """TP-Link Deco mesh. The setup page stores the same settings in <data dir>/deco.json, which wins over these."""

    host: str | None = None        # the main Deco's LAN address, e.g. 192.168.68.1
    password: str | None = None    # the Deco admin password (the one the Deco app asks for)
    username: str = "admin"
    name: str | None = None        # unused since 0.4.1 (was the internet sensor's name); kept so old configs load


@dataclass
class ButterConfig:
    """Butter's web build, served on a port of its own with a forward to the gateway (see butter_web.py)."""

    enabled: bool = True
    port: int = 9901
    web_dir: Path | None = None    # None = <data dir>/butter-web, kept up to date from the GitHub release
    repo: str = "motorosgep/butter"
    tag: str = "web"
    asset: str = "butter-web.zip"
    update_hours: float = 6
    auto_update: bool = True       # off when web_dir points at a build you manage yourself


@dataclass
class Config:
    data_dir: Path
    cube: CubeConfig
    midea: MideaConfig
    cards: CardsConfig = field(default_factory=CardsConfig)
    recorder: RecorderConfig = field(default_factory=RecorderConfig)
    solar: SolarConfig = field(default_factory=SolarConfig)
    deco: DecoConfig = field(default_factory=DecoConfig)
    butter: ButterConfig = field(default_factory=ButterConfig)
    log_level: str = "INFO"


def _env(name: str, default: Any) -> Any:
    value = os.environ.get(name)
    return default if value in (None, "") else value


def load(path: str | None = None) -> Config:
    default_dir = "/data" if Path("/data").is_dir() else "data"
    data_dir = Path(_env("BRIDGE_DATA_DIR", default_dir)).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    cfg_path = Path(path or _env("BRIDGE_CONFIG", data_dir / "config.yaml"))
    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        raw = yaml.safe_load(cfg_path.read_text()) or {}
        log.info("Loaded config from %s", cfg_path)
    else:
        log.info("No config file at %s; using defaults and environment", cfg_path)

    c = raw.get("cube") or {}
    cube = CubeConfig(
        host=str(_env("CUBE_HOST", c.get("host", "ihost"))),
        app_name=str(_env("CUBE_APP_NAME", c.get("app_name", "ihost-bridge"))),
        service_host=_env("CUBE_SERVICE_HOST", c.get("service_host")),
        public_host=_env("CUBE_PUBLIC_HOST", c.get("public_host")),
        port=int(_env("BRIDGE_PORT", c.get("port", 9900))),
        webhook_any_source=str(_env("WEBHOOK_ANY_SOURCE", c.get("webhook_any_source", False))).lower() in ("1", "true", "yes"),
    )
    cards_raw = raw.get("cards") or {}
    cards = CardsConfig(heatpump=bool(cards_raw.get("heatpump", False)))

    m = raw.get("midea") or {}
    devices = [
        MideaDeviceConfig(device_id=int(d["device_id"]), name=d.get("name"), ip=d.get("ip"))
        for d in (m.get("devices") or [])
    ]
    keys_file = _env("MIDEA_KEYS_FILE", m.get("keys_file"))
    midea = MideaConfig(
        enabled=bool(m.get("enabled", True)),
        keys_file=Path(keys_file).expanduser() if keys_file else data_dir / "midea-devices.json",
        discover=bool(m.get("discover", True)),
        devices=devices,
    )

    r = raw.get("recorder") or {}
    recorder = RecorderConfig(
        enabled=str(_env("RECORDER_ENABLED", r.get("enabled", True))).lower() not in ("0", "false", "no"),
        snapshot_interval=int(_env("RECORDER_SNAPSHOT_INTERVAL", r.get("snapshot_interval", 900))),
        retention_days=int(_env("RECORDER_RETENTION_DAYS", r.get("retention_days", 400))),
    )

    so = raw.get("solar") or {}
    so_api = so.get("api") or {}
    solar = SolarConfig(
        kiosk_url=_env("SOLAR_KIOSK_URL", so.get("kiosk_url")),
        name=so.get("name"),
        api_host=_env("SOLAR_API_HOST", so_api.get("host")),
        api_user=_env("SOLAR_API_USER", so_api.get("user_name")),
        api_code=_env("SOLAR_API_CODE", so_api.get("system_code")),
        station_code=_env("SOLAR_STATION_CODE", so_api.get("station_code")),
    )

    de = raw.get("deco") or {}
    deco = DecoConfig(
        host=_env("DECO_HOST", de.get("host")),
        password=_env("DECO_PASSWORD", de.get("password")),
        username=str(de.get("username") or "admin"),
        name=de.get("name"),
    )

    bu = raw.get("butter") or {}
    web_dir = _env("BUTTER_WEB_DIR", bu.get("web_dir"))
    butter = ButterConfig(
        enabled=str(_env("BUTTER_WEB", bu.get("enabled", True))).lower() not in ("0", "false", "no"),
        port=int(_env("BUTTER_PORT", bu.get("port", 9901))),
        web_dir=Path(web_dir).expanduser().resolve() if web_dir else None,
        repo=str(bu.get("repo") or "motorosgep/butter"),
        tag=str(bu.get("tag") or "web"),
        asset=str(bu.get("asset") or "butter-web.zip"),
        update_hours=float(bu.get("update_hours", 6)),
        auto_update=bool(bu.get("auto_update", web_dir is None)),
    )

    level = str(_env("LOG_LEVEL", raw.get("log_level", "INFO"))).upper()
    return Config(
        data_dir=data_dir,
        cube=cube,
        midea=midea,
        cards=cards,
        recorder=recorder,
        solar=solar,
        deco=deco,
        butter=butter,
        log_level=level,
    )
