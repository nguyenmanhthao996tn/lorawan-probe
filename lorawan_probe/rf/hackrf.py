"""Transmit one frame with a HackRF through `hackrf_transfer`."""

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import fsk

# Tune below the channel so the LO leakage stays off it
LO_OFFSET_HZ = 500_000
BASEBAND_FILTER_HZ = 1_750_000
MAX_TX_GAIN = 47


class HackRFError(RuntimeError):
    pass


@dataclass(frozen=True)
class Transmission:
    output: str
    megabytes: float | None  # None: hackrf_transfer printed no transfer line
    power_dbfs: float | None

    @property
    def confirmed(self) -> bool:
        return self.megabytes is not None


_TRANSFER_LINE = re.compile(r"([\d.]+)\s*MB\s*/\s*[\d.]+\s*sec.*?average power\s+(-?[\d.]+|-?inf)\s*dBfs")
_FAILURES = ("couldn't transfer any bytes", "hackrf_open() failed", "failed", "error")


def parse(output: str) -> Transmission:
    """Read the transfer line of hackrf_transfer, which can exit 0 after a failure."""
    lowered = output.lower()
    for marker in _FAILURES:
        if marker in lowered:
            line = next(l for l in output.splitlines() if marker in l.lower())
            raise HackRFError(f"hackrf_transfer reported a problem: {line.strip()}")
    lines = _TRANSFER_LINE.findall(output)
    if not lines:
        return Transmission(output, None, None)
    megabytes = max(float(mb) for mb, _ in lines)
    try:
        power = float(lines[-1][1])
    except ValueError:
        power = None
    if megabytes == 0:
        raise HackRFError("hackrf_transfer transferred no data")
    return Transmission(output, megabytes, power)


def check_tool():
    if shutil.which("hackrf_transfer") is None:
        raise HackRFError("hackrf_transfer not found (sudo apt install hackrf)")


def samples(phy_payload: bytes, correction_hz: float = 0.0, whitening: str = fsk.DEFAULT_WHITENING):
    return fsk.modulate(fsk.frame(phy_payload, whitening), LO_OFFSET_HZ + correction_hz)


def command(path: Path, frequency_hz: int, gain: int) -> list[str]:
    """The RF amplifier stays off (-a 0)."""
    if not 0 <= gain <= MAX_TX_GAIN:
        raise HackRFError(f"TX gain must be 0 to {MAX_TX_GAIN} dB")
    return [
        "hackrf_transfer",
        "-t", str(path),
        "-f", str(frequency_hz - LO_OFFSET_HZ),
        "-s", str(fsk.SAMPLE_RATE),
        "-b", str(BASEBAND_FILTER_HZ),
        "-x", str(gain),
        "-a", "0",
    ]


def transmit(
    phy_payload: bytes,
    frequency_hz: int,
    gain: int,
    correction_hz: float = 0.0,
    whitening: str = fsk.DEFAULT_WHITENING,
) -> Transmission:
    """Send one burst. Raises if hackrf_transfer fails or reports a problem."""
    with tempfile.TemporaryDirectory(prefix="lorawan-rf-") as directory:
        path = Path(directory) / "burst.cs8"
        samples(phy_payload, correction_hz, whitening).tofile(path)
        arguments = command(path, frequency_hz, gain)
        try:
            done = subprocess.run(arguments, capture_output=True, text=True, timeout=20)
        except FileNotFoundError:
            raise HackRFError("hackrf_transfer not found (sudo apt install hackrf)") from None
        except subprocess.TimeoutExpired:
            raise HackRFError("hackrf_transfer did not finish within 20 s") from None
    output = (done.stdout + done.stderr).strip()
    if done.returncode != 0:
        tail = "\n".join(output.splitlines()[-6:])
        raise HackRFError(f"hackrf_transfer failed ({done.returncode}):\n{tail}")
    return parse(output)
