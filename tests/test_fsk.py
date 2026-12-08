import pytest

np = pytest.importorskip("numpy")

from lorawan_probe.rf import fsk, hackrf  # noqa: E402

PHY = bytes.fromhex("40040302010001000195437687" "2e6f1d2a")


def _crc_bitwise(data: bytes) -> int:
    crc = 0x1D0F
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc ^ 0xFFFF


def demodulate(iq, offset_hz, whitening=fsk.DEFAULT_WHITENING) -> bytes:
    """Discriminator receiver: returns the PHY payload after checking the CRC."""
    x = iq[0::2].astype(float) + 1j * iq[1::2].astype(float)
    on = np.flatnonzero(np.abs(x) > 50)
    x = x[on[0] : on[-1] + 1]
    x *= np.exp(-2j * np.pi * offset_hz * np.arange(len(x)) / fsk.SAMPLE_RATE)
    level = np.angle(x[1:] * np.conj(x[:-1])) > 0
    step = fsk.SAMPLE_RATE // fsk.BITRATE
    marker = "".join(f"{b:08b}" for b in fsk.PREAMBLE[-2:] + fsk.SYNC_WORD)
    for phase in range(step):
        bits = "".join("1" if v else "0" for v in level[phase::step])
        start = bits.find(marker)
        if start < 0:
            continue
        rest = bits[start + len(marker) :]
        raw = bytes(int(rest[i : i + 8], 2) for i in range(0, len(rest) - 7, 8))
        body = fsk.whiten(raw, whitening)
        length = body[0]
        if len(body) >= length + 3:
            crc = int.from_bytes(body[length + 1 : length + 3], "big")
            if crc == _crc_bitwise(body[: length + 1]):
                return body[1 : length + 1]
    raise AssertionError("no valid frame found")


def test_crc_matches_bitwise_reference():
    for data in (b"", b"123456789", PHY, bytes(range(256))):
        assert fsk.crc16(data) == _crc_bitwise(data)


def test_pn9_sequence():
    assert fsk.keystream(16, "pn9").hex() == "ffe11d9aed853324ea7ad2397097570a"
    assert fsk.keystream(4, "pn9-reversed").hex() == "ff87b859"
    assert fsk.whiten(fsk.whiten(PHY)) == PHY


def test_default_whitening_is_the_one_a_gateway_accepted():
    assert fsk.DEFAULT_WHITENING == "pn9-reversed"
    assert fsk.keystream(4).hex() == "ff87b859"
    assert fsk.frame(PHY) == fsk.frame(PHY, "pn9-reversed")


def test_frame_layout():
    data = fsk.frame(PHY)
    assert data[:8] == bytes.fromhex("aaaaaaaaaac194c1")
    body = fsk.whiten(data[8:])
    assert body[0] == len(PHY) and body[1:-2] == PHY
    with pytest.raises(ValueError):
        fsk.frame(bytes(256))


@pytest.mark.parametrize("whitening", fsk.WHITENING)
@pytest.mark.parametrize("correction", [0, -18_000])
def test_round_trip(whitening, correction):
    iq = hackrf.samples(PHY, correction, whitening)
    assert demodulate(iq, hackrf.LO_OFFSET_HZ + correction, whitening) == PHY


def test_waveform_levels_deviation_and_silence():
    iq = hackrf.samples(PHY)
    x = iq[0::2].astype(float) + 1j * iq[1::2].astype(float)
    assert 0.78 * 127 < np.abs(x).max() < 0.82 * 127
    on = np.flatnonzero(np.abs(x))
    assert on[0] >= 0.02 * fsk.SAMPLE_RATE
    assert len(x) - on[-1] >= 0.2 * fsk.SAMPLE_RATE
    burst = x[np.abs(x) > 100]
    frequency = np.angle(burst[1:] * np.conj(burst[:-1])) * fsk.SAMPLE_RATE / (2 * np.pi)
    deviation = frequency - hackrf.LO_OFFSET_HZ
    # 8-bit quantisation adds noise to single samples
    assert np.percentile(deviation, 99) == pytest.approx(25_000, abs=4_000)
    assert np.percentile(deviation, 1) == pytest.approx(-25_000, abs=4_000)


def test_command_tunes_below_the_channel_with_the_amplifier_off(tmp_path):
    arguments = hackrf.command(tmp_path / "x", 922_500_000, 20)
    options = dict(zip(arguments[1::2], arguments[2::2]))
    assert options["-f"] == "922000000" and options["-a"] == "0" and options["-x"] == "20"
    with pytest.raises(hackrf.HackRFError):
        hackrf.command(tmp_path / "x", 922_500_000, 48)


GOOD = """call hackrf_set_freq()
 0.9 MB /  0.113 sec =  8.0 MB/second, average power -35.2 dBfs

Exiting...
"""


def test_parse_reads_the_transfer_line():
    result = hackrf.parse(GOOD)
    assert result.confirmed and result.megabytes == 0.9 and result.power_dbfs == -35.2


def test_parse_without_a_transfer_line_is_unconfirmed_not_failed():
    assert not hackrf.parse("Exiting...\n").confirmed


@pytest.mark.parametrize(
    "output",
    [
        "Couldn't transfer any bytes for one second.\n",
        "hackrf_open() failed: HackRF not found (-5)\n",
        " 0.0 MB /  1.000 sec =  0.0 MB/second, average power -inf dBfs\n",
    ],
)
def test_parse_rejects_failures(output):
    with pytest.raises(hackrf.HackRFError):
        hackrf.parse(output)


def test_transmit_checks_the_output_not_only_the_exit_status(monkeypatch):
    class Done:
        returncode = 0
        stdout = "Couldn't transfer any bytes for one second.\n"
        stderr = ""

    monkeypatch.setattr(hackrf.subprocess, "run", lambda *a, **k: Done())
    with pytest.raises(hackrf.HackRFError, match="Couldn't"):
        hackrf.transmit(PHY, 922_500_000, 20)
    Done.stdout = GOOD
    assert hackrf.transmit(PHY, 922_500_000, 20).confirmed
