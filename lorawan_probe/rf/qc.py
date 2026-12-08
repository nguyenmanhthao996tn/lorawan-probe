"""Collect MQTT events, match them to the frames sent and judge each gateway.

The client only subscribes. It never publishes.
"""

import json
import math
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum

from chirpstack_api import gw, integration
from google.protobuf import json_format
from google.protobuf.message import DecodeError

from . import fsk

FREQUENCY_TOLERANCE_HZ = 1000
APPLICATION_TOPIC = "application/+/device/+/event/up"
CONNECT_ATTEMPTS = 3


class MqttError(RuntimeError):
    pass


class Verdict(StrEnum):
    PASS = "PASS"
    PARTIAL = "PARTIAL"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"
    INFO = "INFO"


@dataclass(frozen=True)
class Sent:
    seq: int
    fcnt: int
    frequency_hz: int
    phy_payload: bytes
    app_payload: bytes


@dataclass(frozen=True)
class Uplink:
    gateway: str
    phy_payload: bytes
    frequency_hz: int
    modulation: str  # "fsk", "lora", ...
    bitrate: int | None
    rssi: int
    crc_bad: bool
    received_at: float


@dataclass(frozen=True)
class Score:
    gateway: str
    label: str
    frequency_hz: int
    sent: int
    received: int
    rssi: tuple[int, ...]
    verdict: Verdict
    detail: str


def _decode(message_type, payload: bytes):
    """ChirpStack publishes protobuf, or JSON if so configured."""
    message = message_type()
    if payload[:1] == b"{":
        json_format.Parse(payload, message, ignore_unknown_fields=True)
    else:
        message.ParseFromString(payload)
    return message


@dataclass
class Collector:
    """Everything heard during a run. `handle` is safe to call from any thread."""

    ignore_gateways: frozenset[str] = frozenset()
    uplinks: list[Uplink] = field(default_factory=list)
    app_payloads: dict[bytes, tuple[str, ...]] = field(default_factory=dict)
    app_events: int = 0
    seen: Counter = field(default_factory=Counter)  # events per gateway
    stats: dict[str, Counter] = field(default_factory=dict)
    undecoded: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def handle(self, topic: str, payload: bytes):
        """Take one message and return the decoded uplink or status, if any."""
        parts = topic.split("/")
        try:
            if parts[0] == "application":
                self._application(payload)
                return None
            if len(parts) < 5 or parts[-4] != "gateway" or parts[-2] != "event":
                return None
            gateway, event = parts[-3].lower(), parts[-1]
            if gateway in self.ignore_gateways:
                return None
            with self._lock:
                self.seen[gateway] += 1
            if event == "up":
                return self._uplink(gateway, payload)
            if event == "stats":
                return self._status(gateway, payload)
        except (DecodeError, json_format.ParseError, UnicodeDecodeError):
            with self._lock:
                self.undecoded += 1
        return None

    def _uplink(self, gateway: str, payload: bytes) -> Uplink:
        frame = _decode(gw.UplinkFrame, payload)
        modulation = frame.tx_info.modulation.WhichOneof("parameters") or "unknown"
        uplink = Uplink(
            gateway=gateway,
            phy_payload=bytes(frame.phy_payload),
            frequency_hz=frame.tx_info.frequency,
            modulation=modulation,
            bitrate=frame.tx_info.modulation.fsk.datarate if modulation == "fsk" else None,
            rssi=frame.rx_info.rssi,
            crc_bad=frame.rx_info.crc_status == gw.CRCStatus.BAD_CRC,
            received_at=time.time(),
        )
        with self._lock:
            self.uplinks.append(uplink)
        return uplink

    def _status(self, gateway: str, payload: bytes):
        status = _decode(gw.GatewayStats, payload)
        with self._lock:
            totals = self.stats.setdefault(gateway, Counter())
            totals["rx"] += status.rx_packets_received
            totals["rx_ok"] += status.rx_packets_received_ok
        return status

    def _application(self, payload: bytes):
        event = _decode(integration.UplinkEvent, payload)
        gateways = tuple(info.gateway_id.lower() for info in event.rx_info)
        with self._lock:
            self.app_events += 1
            self.app_payloads[bytes(event.data)] = gateways

    def matches(self, sent: Sent) -> dict[str, Uplink]:
        """Gateways that reported exactly this frame, correctly received."""
        with self._lock:
            return {
                u.gateway: u
                for u in self.uplinks
                if u.phy_payload == sent.phy_payload and is_good(u, sent.frequency_hz)
            }

    def accepted(self, sent: Sent) -> bool:
        with self._lock:
            return sent.app_payload in self.app_payloads


def is_good(uplink: Uplink, frequency_hz: int) -> bool:
    return (
        uplink.modulation == "fsk"
        and uplink.bitrate == fsk.BITRATE
        and abs(uplink.frequency_hz - frequency_hz) <= FREQUENCY_TOLERANCE_HZ
        and not uplink.crc_bad
    )


def oddities(collector: Collector, sent: list[Sent]) -> list[str]:
    """Receptions that point at a fault: our frame misreported, or damaged FSK."""
    ours = {s.phy_payload: s for s in sent}
    frequencies = {s.frequency_hz for s in sent}
    found = Counter()
    for u in list(collector.uplinks):
        if u.phy_payload in ours:
            expected = ours[u.phy_payload].frequency_hz
            if not is_good(u, expected):
                found[
                    f"{u.gateway}: our frame reported as {u.modulation} {u.bitrate} at "
                    f"{u.frequency_hz} Hz{', bad CRC' if u.crc_bad else ''} "
                    f"(sent at {expected} Hz)"
                ] += 1
        elif u.modulation == "fsk" and any(
            abs(u.frequency_hz - f) <= FREQUENCY_TOLERANCE_HZ for f in frequencies
        ):
            kind = "with a bad CRC" if u.crc_bad else "that is not ours"
            found[f"{u.gateway}: FSK frame {kind} at {u.frequency_hz} Hz"] += 1
    return [f"{text} ({count}x)" for text, count in found.items()]


def judge(
    collector: Collector,
    sent: list[Sent],
    gateways,
    pass_ratio: float = 0.8,
    connection_lost: bool = False,
) -> list[Score]:
    """Score every gateway at every frequency that was transmitted.

    `gateways` are the configured ones. A gateway that is not listed but heard
    one of our frames is scored too.
    """
    heard = {s: collector.matches(s) for s in sent}
    proven = any(heard.values())
    listed = {g.eui: g for g in gateways}
    euis = list(listed)
    if not euis:
        euis = sorted(collector.seen)
    euis += sorted({eui for found in heard.values() for eui in found} - set(euis))

    frequencies = list(dict.fromkeys(s.frequency_hz for s in sent))
    scores = []
    for eui in euis:
        expected = listed[eui].fsk_hz if eui in listed else ()
        label = listed[eui].label if eui in listed else ""
        counts = {
            f: [heard[s][eui] for s in sent if s.frequency_hz == f and eui in heard[s]]
            for f in frequencies
        }
        for frequency in frequencies:
            total = sum(s.frequency_hz == frequency for s in sent)
            uplinks = counts[frequency]
            received = len(uplinks)
            if expected and frequency not in expected:
                verdict, detail = Verdict.INFO, "not this gateway's FSK frequency"
            elif received >= math.ceil(pass_ratio * total - 1e-9):
                verdict, detail = Verdict.PASS, ""
            elif connection_lost:
                verdict, detail = Verdict.INCONCLUSIVE, "the MQTT connection dropped"
            elif received:
                verdict, detail = Verdict.PARTIAL, ""
            elif not expected and any(counts.values()):
                verdict, detail = Verdict.INFO, "this gateway received another frequency"
            elif not collector.seen[eui]:
                verdict, detail = Verdict.INCONCLUSIVE, "no event from this gateway"
            elif not proven:
                verdict = Verdict.INCONCLUSIVE
                detail = "no gateway received anything, so the transmitter is unproven"
            else:
                verdict, detail = Verdict.FAIL, "online, but nothing received"
            scores.append(
                Score(eui, label, frequency, total, received,
                      tuple(u.rssi for u in uplinks), verdict, detail)
            )
    return scores


class Subscriber:
    """Feeds a Collector from the broker while the context is open."""

    def __init__(self, settings, collector: Collector, on_event=None, timeout_s: float = 10):
        import paho.mqtt.client as mqtt

        self.collector = collector
        self.on_event = on_event
        self.timeout_s = timeout_s
        self.settings = settings
        self.connection_lost = False
        self.application_allowed = False
        self._topic = f"{settings.topic_prefix}/gateway/+/event/+"
        self._ready = threading.Event()
        self._failure = None
        self._requests = {}
        self._closing = False
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if settings.username:
            self._client.username_pw_set(settings.username, settings.password)
        if settings.tls:
            self._client.tls_set()
        self._client.connect_timeout = timeout_s
        self._client.on_connect = self._connected
        self._client.on_subscribe = self._subscribed
        self._client.on_disconnect = self._disconnected
        self._client.on_message = self._message

    def _connected(self, client, userdata, flags, reason, properties):
        if reason.is_failure:
            self._failure = f"the broker refused the connection: {reason}"
            self._ready.set()
            return
        for topic in (self._topic, APPLICATION_TOPIC):
            _, request = client.subscribe(topic)
            self._requests[request] = topic

    def _subscribed(self, client, userdata, request, reasons, properties):
        topic = self._requests.pop(request, None)
        allowed = not any(reason.is_failure for reason in reasons)
        if topic == APPLICATION_TOPIC:
            self.application_allowed = allowed
        elif topic == self._topic and not allowed:
            self._failure = f"the broker refused the subscription to {topic}"
        if not self._requests:
            self._ready.set()

    def _disconnected(self, client, userdata, flags, reason, properties):
        if not self._closing:
            self.connection_lost = True

    def _message(self, client, userdata, message):
        decoded = self.collector.handle(message.topic, message.payload)
        if decoded is not None and self.on_event:
            self.on_event(message.topic, decoded)

    def __enter__(self):
        address = f"{self.settings.host}:{self.settings.port}"
        for attempt in range(1, CONNECT_ATTEMPTS + 1):
            try:
                self._client.connect(self.settings.host, self.settings.port, keepalive=30)
                break
            except (OSError, ValueError) as error:
                if attempt == CONNECT_ATTEMPTS:
                    raise MqttError(f"cannot connect to {address}: {error}") from None
                time.sleep(2)
        self._client.loop_start()
        if not self._ready.wait(self.timeout_s):
            self._failure = f"no reply from the broker at {address}"
        if self._failure:
            self.__exit__()
            raise MqttError(self._failure)
        return self

    def __exit__(self, *exc):
        self._closing = True
        self._client.disconnect()
        self._client.loop_stop()
