"""Load and validate the RF test configuration (rf.toml)."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .. import config as probe
from ..config import ConfigError, _Table
from . import fsk, hackrf


@dataclass(frozen=True)
class Mqtt:
    host: str
    port: int
    username: str
    password: str
    tls: bool
    topic_prefix: str


@dataclass(frozen=True)
class Tx:
    frequencies_hz: tuple[int, ...]
    gain: int
    ppm: float
    packets: int
    interval_s: float
    whitening: str


@dataclass(frozen=True)
class ExpectedGateway:
    eui: str  # 16 lower case hex characters
    label: str
    fsk_hz: tuple[int, ...]  # empty if unknown


@dataclass(frozen=True)
class RfConfig:
    mqtt: Mqtt
    tx: Tx
    gateways: tuple[ExpectedGateway, ...]
    pass_ratio: float
    probe: probe.Config  # device keys and frame counter file


def _frequencies(table: _Table, key: str, default) -> tuple[int, ...]:
    values = table.take(key, list, default)
    for value in values:
        if not isinstance(value, int) or not 100_000_000 <= value <= 6_000_000_000:
            raise ConfigError(f"{table.where}: '{key}' must list frequencies in Hz")
    return tuple(dict.fromkeys(values))


def load(path: str | Path) -> RfConfig:
    path = Path(path)
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"{path}: {error}") from None

    root = _Table(data, "top level")
    device_config = root.take("device_config", str, "config.toml")
    pass_ratio = root.take("pass_ratio", float, 0.8, 0.01, 1)

    table = _Table(root.take("mqtt", dict), "[mqtt]")
    mqtt = Mqtt(
        host=table.take("host", str),
        port=table.take("port", int, 1883, 1, 65535),
        username=table.take("username", str, ""),
        password=table.take("password", str, ""),
        tls=table.take("tls", bool, False),
        topic_prefix=table.take("topic_prefix", str).strip("/"),
    )
    table.done()

    table = _Table(root.take("tx", dict), "[tx]")
    frequencies = _frequencies(table, "frequencies_hz", [])
    if not frequencies:
        raise ConfigError("[tx]: set 'frequencies_hz'")
    whitening = table.take("whitening", str, fsk.DEFAULT_WHITENING)
    if whitening not in fsk.WHITENING:
        raise ConfigError(f"[tx]: 'whitening' must be one of {', '.join(fsk.WHITENING)}")
    tx = Tx(
        frequencies_hz=frequencies,
        gain=table.take("gain", int, 20, 0, hackrf.MAX_TX_GAIN),
        ppm=table.take("ppm", float, 0.0, -100, 100),
        packets=table.take("packets", int, 10, 1),
        interval_s=table.take("interval_s", float, 5, 1),
        whitening=whitening,
    )
    table.done()

    gateways = []
    for index, raw in enumerate(root.take("gateway", list, []), 1):
        table = _Table(raw, f"gateway #{index}")
        gateways.append(
            ExpectedGateway(
                eui=table.take_hex("eui", 8).hex(),
                label=table.take("label", str, ""),
                fsk_hz=_frequencies(table, "fsk_hz", []),
            )
        )
        table.done()
    if len({g.eui for g in gateways}) != len(gateways):
        raise ConfigError("gateway EUIs must be unique")
    root.done()

    device = probe.load(path.parent / device_config, require_cases=False)
    emulated = device.gateway.eui.hex()
    if any(g.eui == emulated for g in gateways):
        raise ConfigError(f"gateway {emulated} is the one lorawan-probe emulates")
    return RfConfig(mqtt, tx, tuple(gateways), pass_ratio, device)
