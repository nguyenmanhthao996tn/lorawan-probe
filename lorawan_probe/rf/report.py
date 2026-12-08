"""Console, Markdown and JSON output of an RF run."""

import dataclasses
import json
import os
from pathlib import Path
from statistics import median


def _rssi(values) -> str:
    return f"{median(values):.0f}" if values else "-"


def table(scores) -> str:
    lines = [
        "| Gateway | Label | MHz | Received | Median RSSI | Verdict | Detail |",
        "|---|---|---|---|---|---|---|",
    ]
    lines += [
        f"| `{s.gateway}` | {s.label} | {s.frequency_hz / 1e6:.3f} | {s.received}/{s.sent} "
        f"| {_rssi(s.rssi)} | {s.verdict} | {s.detail} |"
        for s in scores
    ]
    return "\n".join(lines)


def markdown(run: dict, scores, notes: list[str]) -> str:
    settings = "\n".join(f"| {key} | {value} |" for key, value in run.items())
    sections = [
        "# HackRF FSK uplink test",
        f"| Setting | Value |\n|---|---|\n{settings}",
        "## Gateway results\n\n" + table(scores),
    ]
    if notes:
        sections.append("## Notes\n\n" + "\n".join(f"- {note}" for note in notes))
    sections.append(
        "## Limits\n\n"
        "- A PASS shows that the gateway demodulates this FSK uplink at this frequency.\n"
        "- HackRF output power is not calibrated: nothing here measures sensitivity or range.\n"
        "- FSK downlink was not tested."
    )
    return "\n\n".join(sections) + "\n"


def write(path: Path, text: str):
    """Replace the file atomically, so it stays readable during a run."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text)
    os.replace(temp, path)


def to_json(run: dict, sent, collector, scores, notes) -> str:
    packets = [
        {
            "seq": s.seq,
            "fcnt": s.fcnt,
            "frequency_hz": s.frequency_hz,
            "phy_payload": s.phy_payload.hex(),
            "gateways": {eui: u.rssi for eui, u in collector.matches(s).items()},
            "application_event": collector.accepted(s),
        }
        for s in sent
    ]
    return json.dumps(
        {
            "run": run,
            "scores": [dataclasses.asdict(s) for s in scores],
            "packets": packets,
            "gateway_status_totals": collector.stats,
            "notes": notes,
        },
        indent=2,
    )
