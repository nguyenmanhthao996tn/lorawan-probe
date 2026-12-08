import json

import pytest

pytest.importorskip("numpy")
pytest.importorskip("chirpstack_api")

from chirpstack_api import gw, integration  # noqa: E402
from helpers import config_text  # noqa: E402

from lorawan_probe.rf import cli, config, hackrf, qc  # noqa: E402

A, B = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"
LOW, HIGH = 922_500_000, 922_700_000


def sent(seq, frequency=LOW):
    return qc.Sent(seq, seq, frequency, bytes([0x40, seq, frequency % 251]), bytes([seq]))


def deliver(collector, gateway, packet, frequency=None, crc=gw.CRCStatus.CRC_OK, as_json=False):
    frame = gw.UplinkFrame(phy_payload=packet.phy_payload)
    frame.tx_info.frequency = frequency or packet.frequency_hz
    frame.tx_info.modulation.fsk.datarate = 50000
    frame.rx_info.gateway_id = gateway
    frame.rx_info.rssi = -60
    frame.rx_info.crc_status = crc
    if as_json:
        from google.protobuf.json_format import MessageToJson

        payload = MessageToJson(frame).encode()
    else:
        payload = frame.SerializeToString()
    collector.handle(f"as923_2/gateway/{gateway}/event/up", payload)


def online(collector, gateway):
    status = gw.GatewayStats(gateway_id=gateway, rx_packets_received=3)
    collector.handle(f"as923_2/gateway/{gateway}/event/stats", status.SerializeToString())


def verdicts(scores):
    return {(s.gateway, s.frequency_hz): s.verdict for s in scores}


def listed(eui, *fsk_hz):
    return config.ExpectedGateway(eui, "", fsk_hz)


@pytest.mark.parametrize("as_json", [False, True])
def test_matches_protobuf_and_json(as_json):
    collector = qc.Collector()
    deliver(collector, A, sent(1), as_json=as_json)
    assert list(collector.matches(sent(1))) == [A]
    assert collector.matches(sent(2)) == {}


def test_bad_crc_and_wrong_frequency_do_not_count():
    collector = qc.Collector()
    deliver(collector, A, sent(1), crc=gw.CRCStatus.BAD_CRC)
    deliver(collector, B, sent(1), frequency=HIGH)
    assert collector.matches(sent(1)) == {}
    assert len(qc.oddities(collector, [sent(1)])) == 2


@pytest.mark.parametrize(
    "count, verdict", [(10, "PASS"), (8, "PASS"), (7, "PARTIAL"), (1, "PARTIAL")]
)
def test_pass_ratio(count, verdict):
    collector = qc.Collector()
    packets = [sent(i) for i in range(1, 11)]
    for packet in packets[:count]:
        deliver(collector, A, packet)
    assert verdicts(qc.judge(collector, packets, [listed(A, LOW)])) == {(A, LOW): verdict}


def test_fail_needs_an_online_gateway_and_a_proven_transmitter():
    packets = [sent(1)]
    gateways = [listed(A, LOW), listed(B, LOW)]
    collector = qc.Collector()
    online(collector, B)
    result = verdicts(qc.judge(collector, packets, gateways))
    assert result == {(A, LOW): "INCONCLUSIVE", (B, LOW): "INCONCLUSIVE"}
    deliver(collector, A, packets[0])
    assert verdicts(qc.judge(collector, packets, gateways))[B, LOW] == "FAIL"
    lost = verdicts(qc.judge(collector, packets, gateways, connection_lost=True))
    assert lost == {(A, LOW): "PASS", (B, LOW): "INCONCLUSIVE"}


def test_other_frequency_is_information():
    collector = qc.Collector()
    packets = [sent(1, LOW), sent(2, HIGH)]
    deliver(collector, A, packets[0])
    deliver(collector, B, packets[1])
    # A declares its frequency, B does not and was not listed
    result = verdicts(qc.judge(collector, packets, [listed(A, LOW)]))
    assert result == {
        (A, LOW): "PASS", (A, HIGH): "INFO", (B, LOW): "INFO", (B, HIGH): "PASS",
    }


def test_ignored_gateway_and_garbage():
    collector = qc.Collector(ignore_gateways=frozenset({A}))
    deliver(collector, A, sent(1))
    collector.handle(f"as923_2/gateway/{B}/event/up", b"\xff\xff\xff")
    assert collector.uplinks == [] and collector.undecoded == 1


def test_application_event():
    event = integration.UplinkEvent(data=sent(1).app_payload)
    collector = qc.Collector()
    collector.handle("application/x/device/y/event/up", event.SerializeToString())
    assert collector.accepted(sent(1)) and not collector.accepted(sent(2))


def test_exit_code():
    collector = qc.Collector()
    assert cli.exit_code([]) == 2
    deliver(collector, A, sent(1))
    assert cli.exit_code(qc.judge(collector, [sent(1)], [])) == 0


def write_config(tmp_path, extra=""):
    (tmp_path / "config.toml").write_text(config_text())
    path = tmp_path / "rf.toml"
    path.write_text(
        '[mqtt]\nhost = "127.0.0.1"\ntopic_prefix = "as923_2"\n'
        f"[tx]\nfrequencies_hz = [{LOW}]\ninterval_s = 1\n{extra}"
    )
    return path


def test_config_rejects_the_emulated_gateway(tmp_path):
    path = write_config(tmp_path, '[[gateway]]\neui = "0102030405060708"\n')
    with pytest.raises(config.ConfigError, match="emulates"):
        config.load(path)


def test_run_writes_a_report_and_advances_the_counter(tmp_path, monkeypatch):
    path = write_config(tmp_path)
    collectors = []

    class FakeSubscriber:
        connection_lost = False
        application_allowed = True

        def __init__(self, settings, collector, on_event=None):
            collectors.append(collector)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    def transmit(phy, frequency, *args):
        deliver(collectors[0], A, qc.Sent(0, 0, frequency, phy, b""))

    monkeypatch.setattr(qc, "Subscriber", FakeSubscriber)
    monkeypatch.setattr(hackrf, "check_tool", lambda: None)
    monkeypatch.setattr(hackrf, "transmit", transmit)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    reports = tmp_path / "reports"
    code = cli.main(["run", "-c", str(path), "--packets", "2", "--reports", str(reports)])
    assert code == 0
    result = json.loads(next(reports.glob("*.json")).read_text())
    assert result["scores"][0]["received"] == 2
    state = json.loads((tmp_path / "config.state.json").read_text())
    assert state["01020304"]["fcnt_up"] == 2
    assert "PASS" in next(reports.glob("*.md")).read_text()
