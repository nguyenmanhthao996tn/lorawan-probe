"""Command line entry point of lorawan-rf."""

import argparse
import dataclasses
import secrets
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

from .. import lorawan
from ..config import ConfigError
from ..state import State, StateError
from . import config as configuration
from . import fsk, hackrf, qc, report

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_ERROR = 2


def _mhz(text: str) -> int:
    """922.5 (MHz) -> 922500000."""
    value = round(float(text) * 1e6)
    if not 100_000_000 <= value <= 6_000_000_000:
        raise argparse.ArgumentTypeError("give the frequency in MHz")
    return value


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", default="rf.toml", help="default: rf.toml")

    radio = argparse.ArgumentParser(add_help=False)
    radio.add_argument("--freq", type=_mhz, action="append", help="MHz (repeatable)")
    radio.add_argument("--gain", type=int, help="HackRF TX VGA gain, 0 to 47 dB")
    radio.add_argument("--ppm", type=float, help="frequency correction")
    radio.add_argument("--whitening", choices=fsk.WHITENING)
    radio.add_argument("--confirmed", action="store_true", help="ask for a downlink ACK")

    parser = argparse.ArgumentParser(
        prog="lorawan-rf",
        description="Send LoRaWAN FSK uplinks with a HackRF and check which gateways hear them.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    build = commands.add_parser(
        "build", parents=[common, radio], help="write the IQ file, transmit nothing"
    )
    build.add_argument("-o", "--output", default="burst.cs8")

    watch = commands.add_parser(
        "watch", parents=[common], help="show gateway traffic, transmit nothing"
    )
    watch.add_argument("--seconds", type=_positive, default=60)

    run = commands.add_parser("run", parents=[common, radio], help="transmit and judge")
    run.add_argument("--packets", type=_positive, help="packets per frequency")
    run.add_argument("--interval", type=float, help="seconds after each packet")
    run.add_argument("--reports", default="reports", help="report directory")

    sweep = commands.add_parser(
        "sweep", parents=[common, radio], help="step the frequency offset and gain"
    )
    sweep.add_argument("--span-khz", type=float, default=30, help="offset each side")
    sweep.add_argument("--step-khz", type=float, default=10)
    sweep.add_argument("--gains", type=int, nargs="+", help="gain values to try")
    sweep.add_argument("--packets", type=_positive, default=1, help="packets per step")
    sweep.add_argument("--interval", type=float, default=2)
    sweep.add_argument("--all-whitening", action="store_true", help="try every variant")
    return parser


def _load(args) -> configuration.RfConfig:
    config = configuration.load(args.config)
    overrides = {
        "frequencies_hz": tuple(dict.fromkeys(getattr(args, "freq", None) or ())) or None,
        "gain": getattr(args, "gain", None),
        "ppm": getattr(args, "ppm", None),
        "whitening": getattr(args, "whitening", None),
    }
    if args.command == "run":
        overrides["packets"] = args.packets
        overrides["interval_s"] = args.interval
    tx = dataclasses.replace(
        config.tx, **{key: value for key, value in overrides.items() if value is not None}
    )
    if not 0 <= tx.gain <= hackrf.MAX_TX_GAIN:
        raise ConfigError(f"gain must be 0 to {hackrf.MAX_TX_GAIN}")
    if not tx.interval_s >= 1:
        raise ConfigError("the interval must be at least 1 s")
    return dataclasses.replace(config, tx=tx)


def _frame(config, fcnt: int, run_id: bytes, seq: int, confirmed: bool):
    """The payload names the run and packet, so each frame is unique and easy to spot."""
    device = config.probe.device
    app_payload = b"HRF" + run_id + seq.to_bytes(2, "big")
    phy = lorawan.build_uplink(
        device.dev_addr, device.nwk_skey, device.app_skey,
        fcnt, device.fport, app_payload, confirmed,
    )
    return phy, app_payload


class _Transmitter:
    def __init__(self, config, confirmed: bool):
        self.config = config
        self.confirmed = confirmed
        test = config.probe.test
        self.state = State(test.state_file, config.probe.device.dev_addr)
        self.run_id = secrets.token_bytes(2)
        self.seq = 0
        self.last = None

    def send(self, frequency_hz: int, gain: int, correction_hz: float, whitening: str):
        self.seq += 1
        fcnt = self.state.next_fcnt_up()
        phy, app_payload = _frame(self.config, fcnt, self.run_id, self.seq, self.confirmed)
        result = hackrf.transmit(phy, frequency_hz, gain, correction_hz, whitening)
        self.last = result
        return qc.Sent(self.seq, fcnt, frequency_hz, phy, app_payload)


def _radio_note(result) -> str:
    if result is None or not result.confirmed:
        return "hackrf_transfer printed no transfer line"
    power = "?" if result.power_dbfs is None else f"{result.power_dbfs:.1f}"
    return f"sent {result.megabytes:.1f} MB, avg power {power} dBfs"


def _collector(config) -> qc.Collector:
    return qc.Collector(ignore_gateways=frozenset({config.probe.gateway.eui.hex()}))


def _build(config, args) -> int:
    tx = config.tx
    state = State(config.probe.test.state_file, config.probe.device.dev_addr)
    phy, _ = _frame(config, state.fcnt_up, b"\x00\x00", 0, args.confirmed)
    frequency = tx.frequencies_hz[0]
    iq = hackrf.samples(phy, frequency * tx.ppm * 1e-6, tx.whitening)
    iq.tofile(args.output)
    print(f"PHY payload ({len(phy)} bytes): {phy.hex()}")
    print(f"on air: {fsk.frame(phy, tx.whitening).hex()}")
    print(f"wrote {args.output}: {len(iq) // 2} samples, {len(iq) / 2 / fsk.SAMPLE_RATE:.3f} s")
    print("transmit with: " + " ".join(hackrf.command(Path(args.output), frequency, tx.gain)))
    print("The frame counter was not reserved: do not use this file for a scored test.")
    return EXIT_PASS


def _watch(config, args) -> int:
    collector = _collector(config)

    def show(topic: str, event):
        gateway = topic.split("/")[-3]
        now = datetime.now().strftime("%H:%M:%S")
        if isinstance(event, qc.Uplink):
            print(
                f"{now} {gateway} up {event.frequency_hz / 1e6:.3f} MHz {event.modulation}"
                f"{f' {event.bitrate}' if event.bitrate else ''} rssi {event.rssi} "
                f"{len(event.phy_payload)} bytes",
                flush=True,
            )
        else:
            print(
                f"{now} {gateway} stats rx {event.rx_packets_received} "
                f"ok {event.rx_packets_received_ok}",
                flush=True,
            )

    with qc.Subscriber(config.mqtt, collector, show) as subscriber:
        try:
            time.sleep(args.seconds)
        except KeyboardInterrupt:
            pass
        allowed = subscriber.application_allowed
        lost = subscriber.connection_lost

    fsk_count = sum(u.modulation == "fsk" for u in collector.uplinks)
    print(f"\n{len(collector.uplinks)} uplinks ({fsk_count} FSK) from {len(collector.seen)} gateways")
    for gateway in sorted(collector.seen):
        print(f"  {gateway}: {collector.seen[gateway]} events")
    for gateway in config.gateways:
        if not collector.seen[gateway.eui]:
            print(f"  {gateway.eui}: no event")
    print(
        f"application events: {collector.app_events}"
        + ("" if allowed else " (subscription refused)")
    )
    if collector.undecoded:
        print(f"warning: {collector.undecoded} messages could not be decoded")
    if lost:
        print("warning: the MQTT connection dropped")
    return EXIT_PASS if collector.seen else EXIT_ERROR


def exit_code(scores) -> int:
    verdicts = {score.verdict for score in scores}
    if not verdicts or qc.Verdict.INCONCLUSIVE in verdicts:
        return EXIT_ERROR
    if verdicts & {qc.Verdict.FAIL, qc.Verdict.PARTIAL}:
        return EXIT_FAIL
    # Reception on other frequencies alone proves nothing
    return EXIT_PASS if qc.Verdict.PASS in verdicts else EXIT_FAIL


def _run(config, args) -> int:
    hackrf.check_tool()
    tx = config.tx
    transmitter = _Transmitter(config, args.confirmed)
    collector = _collector(config)
    directory = Path(args.reports)
    directory.mkdir(parents=True, exist_ok=True)
    stem = directory / f"{datetime.now():%Y%m%d-%H%M%S}-rf-fsk"
    sent: list[qc.Sent] = []
    failed = None

    with stem.with_suffix(".log").open("w") as log:

        def say(text: str):
            print(text, flush=True)
            print(f"{datetime.now():%H:%M:%S} {text}", file=log, flush=True)

        with qc.Subscriber(config.mqtt, collector) as subscriber:
            started = datetime.now().astimezone()
            total = tx.packets * len(tx.frequencies_hz)
            say(f"{total} packets, gain {tx.gain} dB, {tx.ppm} ppm, whitening {tx.whitening}")
            try:
                for _ in range(tx.packets):
                    for frequency in tx.frequencies_hz:
                        packet = transmitter.send(
                            frequency, tx.gain, frequency * tx.ppm * 1e-6, tx.whitening
                        )
                        time.sleep(tx.interval_s)
                        sent.append(packet)
                        radio = _radio_note(transmitter.last)
                        found = collector.matches(packet)
                        heard = ", ".join(f"{g} ({u.rssi} dBm)" for g, u in sorted(found.items()))
                        say(
                            f"  {packet.seq}/{total} {frequency / 1e6:.3f} MHz fcnt "
                            f"{packet.fcnt}: {heard or 'not received'} [{radio}]"
                        )
                # Late events, such as the application event after deduplication
                time.sleep(3)
            except hackrf.HackRFError as error:
                failed = f"error: {error}"
            except KeyboardInterrupt:
                failed = "interrupted: the results are incomplete"
            lost = subscriber.connection_lost
            application_allowed = subscriber.application_allowed

        scores = qc.judge(collector, sent, config.gateways, config.pass_ratio, lost)
        notes = qc.oddities(collector, sent)
        if sent:
            accepted = sum(collector.accepted(s) for s in sent)
            reached = sum(bool(collector.matches(s)) for s in sent)
            if collector.app_events:
                notes.append(
                    f"ChirpStack application events: {accepted} of {reached} frames "
                    "that reached a gateway"
                )
            else:
                why = "" if application_allowed else " (subscription refused)"
                notes.append(
                    f"No application event was observed{why}. Check the device's frames "
                    "in the ChirpStack web UI."
                )
        if collector.undecoded:
            notes.append(f"{collector.undecoded} MQTT messages could not be decoded")
        if failed:
            notes.append(failed)

        if sent:
            run = {
                "Started": started.isoformat(timespec="seconds"),
                "Frequencies (MHz)": ", ".join(f"{f / 1e6:.3f}" for f in tx.frequencies_hz),
                "Packets sent": len(sent),
                "Frame counters": f"{sent[0].fcnt} to {sent[-1].fcnt}",
                "DevAddr": f"{config.probe.device.dev_addr:08x}",
                "TX VGA gain (dB)": tx.gain,
                "Correction (ppm)": tx.ppm,
                "Whitening": tx.whitening,
                "Confirmed uplinks": args.confirmed,
                "Pass ratio": config.pass_ratio,
            }
            report.write(stem.with_suffix(".md"), report.markdown(run, scores, notes))
            report.write(
                stem.with_suffix(".json"), report.to_json(run, sent, collector, scores, notes)
            )
            say("\n" + report.table(scores))
            for note in notes:
                say(f"note: {note}")
            say(f"\nreport: {stem}.md")

    if failed:
        print(failed, file=sys.stderr)
        return EXIT_ERROR
    return exit_code(scores)


def _sweep(config, args) -> int:
    hackrf.check_tool()
    if not (args.step_khz > 0 and args.span_khz >= 0 and args.interval >= 1):
        raise ConfigError("need step > 0, span >= 0 and interval >= 1")
    tx = config.tx
    steps = int(args.span_khz / args.step_khz + 1e-9)
    # Nearest offsets first
    offsets = sorted((i * args.step_khz * 1000 for i in range(-steps, steps + 1)), key=abs)
    gains = args.gains or [tx.gain]
    variants = fsk.WHITENING if args.all_whitening else (tx.whitening,)
    transmitter = _Transmitter(config, args.confirmed)
    collector = _collector(config)
    hits = []
    with qc.Subscriber(config.mqtt, collector):
        try:
            for frequency in tx.frequencies_hz:
                for variant in variants:
                    for gain in gains:
                        for offset in offsets:
                            correction = frequency * tx.ppm * 1e-6 + offset
                            for _ in range(args.packets):
                                packet = transmitter.send(frequency, gain, correction, variant)
                                time.sleep(args.interval)
                                found = collector.matches(packet)
                                line = (
                                    f"{frequency / 1e6:.3f} MHz {variant} gain {gain} offset "
                                    f"{correction / 1000:+.1f} kHz fcnt {packet.fcnt}: "
                                    f"{', '.join(sorted(found)) or '-'}"
                                )
                                print(line, flush=True)
                                if found:
                                    hits.append(line)
        except KeyboardInterrupt:
            print("interrupted")
        damaged = sum(u.modulation == "fsk" and u.crc_bad for u in collector.uplinks)
    print(f"\n{len(hits)} packets received")
    for line in hits:
        print(f"  {line}")
    if damaged:
        print(f"{damaged} FSK frames with a bad CRC were reported")
    return EXIT_PASS if hits else EXIT_FAIL


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    commands = {"build": _build, "watch": _watch, "run": _run, "sweep": _sweep}
    # Stop cleanly on either signal, also when started in the background
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return commands[args.command](_load(args), args)
    except (ConfigError, StateError, hackrf.HackRFError, qc.MqttError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
