#!/usr/bin/env python3
"""Unit tests for the parts of this server that need no radio.

    python evaluation/test_units.py

The smoke test checks the protocol and the transmit gate against a running
server; this checks the arithmetic and the parsing underneath, which is where
the bugs have actually been. Several of these assert a specific defect does not
come back:

  * mask_for's zero-padding - a mask of the wrong width is rejected by IIOD
    with a bare -22 EINVAL and no hint as to why.
  * spectrum's window correction - without it a full-scale tone reads about
    6 dB low, and every dBFS figure this server reports is wrong by that much.
  * _to_dac's range - transmit full scale is the FULL 16-bit range, not the
    12 bits the receive side uses, and confusing the two costs 24 dB.
  * sample_gpio_pattern's validation - a buffer that is not a whole number of
    cycles produces a clock that stutters once per wrap, which looks like a
    hardware fault and is not.
  * the board profile - an R2 reported with the R1's header table says 3.3 V
    about pins that are 1.8 V, and a safety gate that assumes the R1's power
    passes transmits on an R2 that it should refuse.

Standard library only, and it runs with or without numpy, because dsp.py has
two code paths and CI covers both.
"""

from __future__ import annotations

import array
import math
import os
import json
import re
import pathlib
import struct
import sys
import tempfile
import unittest
import wave
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fishball_sdr_mcp import boards, dsp, radio as radio_mod, server, sigmf  # noqa: E402
from fishball_sdr_mcp.iiod import DEFAULT_PORT, Iiod, mask_for        # noqa: E402


class TestMaskFor(unittest.TestCase):
    """The IIOD scan mask: 8 hex characters per 32 channels, zero-padded."""

    def test_known_masks(self):
        self.assertEqual(mask_for([0, 1], 4), "00000003")
        self.assertEqual(mask_for([0], 1), "00000001")
        self.assertEqual(mask_for([0, 1, 2, 3], 4), "0000000f")
        self.assertEqual(mask_for([2, 3], 4), "0000000c")

    def test_width_is_padded_per_32_channels(self):
        # "3" and "0000000000000003" both fail with -22 EINVAL on a 4-channel
        # device; only the 8-character form works.
        self.assertEqual(len(mask_for([0], 4)), 8)
        self.assertEqual(len(mask_for([0], 32)), 8)
        self.assertEqual(len(mask_for([0], 33)), 16)

    def test_out_of_range_is_refused(self):
        with self.assertRaises(ValueError):
            mask_for([4], 4)
        with self.assertRaises(ValueError):
            mask_for([-1], 4)


class TestTxChannels(unittest.TestCase):
    def test_pairs(self):
        self.assertEqual(radio_mod.tx_channels("0"), [0, 1])       # TX1 I,Q
        self.assertEqual(radio_mod.tx_channels("1"), [2, 3])       # TX2 I,Q
        self.assertEqual(radio_mod.tx_channels("both"), [0, 1, 2, 3])

    def test_both_is_the_union_of_the_two(self):
        self.assertEqual(radio_mod.tx_channels("both"),
                         radio_mod.tx_channels("0") + radio_mod.tx_channels("1"))


class TestTxGate(unittest.TestCase):
    """Opt-OUT: permitted unless explicitly switched off."""

    def test_default_permits(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(radio_mod.tx_allowed())

    def test_off_values_forbid(self):
        for value in ("0", "false", "no", "off", "OFF", " No "):
            with mock.patch.dict(os.environ, {"SDR_MCP_ALLOW_TX": value}):
                self.assertFalse(radio_mod.tx_allowed(), value)

    def test_anything_else_permits(self):
        for value in ("1", "yes", "true", ""):
            with mock.patch.dict(os.environ, {"SDR_MCP_ALLOW_TX": value}):
                self.assertTrue(radio_mod.tx_allowed(), value)


class TestTxBands(unittest.TestCase):
    def test_unset_is_unrestricted(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(radio_mod.tx_bands(), [])

    def test_parses_mhz_ranges(self):
        with mock.patch.dict(os.environ, {"SDR_MCP_TX_BANDS": "2400-2483.5,868-868.6"}):
            self.assertEqual(radio_mod.tx_bands(),
                             [(2400e6, 2483.5e6), (868e6, 868.6e6)])

    def test_whitespace_and_empties_tolerated(self):
        with mock.patch.dict(os.environ, {"SDR_MCP_TX_BANDS": " 2400-2483.5 , , "}):
            self.assertEqual(radio_mod.tx_bands(), [(2400e6, 2483.5e6)])

    def test_malformed_entries_are_skipped_not_fatal(self):
        with mock.patch.dict(os.environ, {"SDR_MCP_TX_BANDS": "rubbish,2400-2483.5"}):
            self.assertEqual(radio_mod.tx_bands(), [(2400e6, 2483.5e6)])

    def test_check_tx_frequency_enforces_them(self):
        r = radio_mod.Radio(uri="ip:127.0.0.1")          # no connection is made
        with mock.patch.dict(os.environ, {"SDR_MCP_TX_BANDS": "2400-2483.5"}):
            r.check_tx_frequency(2_450_000_000)          # in band: no exception
            with self.assertRaises(ValueError):
                r.check_tx_frequency(100_000_000)
        with mock.patch.dict(os.environ, {}, clear=True):
            r.check_tx_frequency(100_000_000)            # unrestricted


class TestRfidField(unittest.TestCase):
    """The bib reader's own web server answers this one, not the radio: the
    reader owns the board while it works, and two things driving one board
    is how you get a reader that stops reading."""

    def test_says_what_to_do_when_no_reader_is_running(self):
        out = server.sdr_rfid_field(url="http://127.0.0.1:1", response_format="markdown")
        self.assertIn("no reader answered", out)
        self.assertIn("host/gui.py", out)

    def test_renders_the_field(self):
        import http.server
        import json
        import threading
        state = {"mode": "live", "reads_per_s": 128.0,
                 "counts": {"epc_ok": 500, "epc_bad": 0, "queries": 500, "acks": 500},
                 "signal": {"q": 2, "verdict": {"level": "good", "says": "Reading 2 bibs cleanly."}},
                 "bibs": {"A": {"epc": "20B8" + "0" * 28, "reads_seen": 300,
                                "dbm": -55.0, "tid": "E280689420004027"}}}

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(state).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            out = server.sdr_rfid_field(url=f"http://127.0.0.1:{srv.server_port}")
        finally:
            srv.shutdown()
        self.assertIn("Reading 2 bibs cleanly.", out)
        self.assertIn("20B8", out)
        self.assertIn("-55.0 dBm", out)
        self.assertIn("4", out)               # four slots a round


class TestHostFromUri(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(radio_mod._host_from_uri("ip:192.168.2.1"),
                         ("192.168.2.1", DEFAULT_PORT))
        self.assertEqual(radio_mod._host_from_uri("192.168.2.1"),
                         ("192.168.2.1", DEFAULT_PORT))
        self.assertEqual(radio_mod._host_from_uri("ip:pluto.local:1234"),
                         ("pluto.local", 1234))


class TestInterleaved(unittest.TestCase):
    def test_pairs(self):
        self.assertEqual(dsp.interleaved_to_complex([1, 2, 3, 4]),
                         [complex(1, 2), complex(3, 4)])

    def test_odd_trailing_value_is_dropped_not_fatal(self):
        self.assertEqual(dsp.interleaved_to_complex([1, 2, 3]), [complex(1, 2)])

    def test_empty(self):
        self.assertEqual(dsp.interleaved_to_complex([]), [])


class TestSpectrum(unittest.TestCase):
    """A tone of known amplitude and frequency must read back as itself."""

    RATE = 1_000_000.0
    CENTER = 100_000_000.0
    N = 1024
    FULL_SCALE = 2047.0          # the AD9361 is 12 bits on receive

    def _tone(self, bin_index: int, amplitude: float):
        return [amplitude * complex(math.cos(2 * math.pi * bin_index * i / self.N),
                                    math.sin(2 * math.pi * bin_index * i / self.N))
                for i in range(self.N)]

    def test_full_scale_tone_reads_0_dbfs(self):
        # This is the window's coherent-gain correction. Without it a Hann
        # window loses 6.02 dB and every level this server reports is wrong.
        freqs, mags = dsp.spectrum(self._tone(64, self.FULL_SCALE),
                                   self.RATE, self.CENTER)
        self.assertAlmostEqual(max(mags), 0.0, delta=0.5)

    def test_tone_lands_on_the_right_frequency(self):
        freqs, mags = dsp.spectrum(self._tone(64, self.FULL_SCALE),
                                   self.RATE, self.CENTER)
        peak = freqs[mags.index(max(mags))]
        self.assertAlmostEqual(peak, self.CENTER + 64 * self.RATE / self.N,
                               delta=self.RATE / self.N)

    def test_negative_offset_lands_below_centre(self):
        freqs, mags = dsp.spectrum(self._tone(self.N - 64, self.FULL_SCALE),
                                   self.RATE, self.CENTER)
        peak = freqs[mags.index(max(mags))]
        self.assertAlmostEqual(peak, self.CENTER - 64 * self.RATE / self.N,
                               delta=self.RATE / self.N)

    def test_half_scale_tone_is_6_db_down(self):
        _, mags = dsp.spectrum(self._tone(64, self.FULL_SCALE / 2),
                               self.RATE, self.CENTER)
        self.assertAlmostEqual(max(mags), -6.02, delta=0.5)

    def test_output_is_sorted_by_frequency(self):
        freqs, _ = dsp.spectrum(self._tone(64, self.FULL_SCALE),
                                self.RATE, self.CENTER)
        self.assertEqual(freqs, sorted(freqs))

    def test_non_power_of_two_input_uses_the_largest_power_of_two(self):
        freqs, mags = dsp.spectrum(self._tone(64, self.FULL_SCALE)[:1000],
                                   self.RATE, self.CENTER)
        self.assertEqual(len(freqs), 512)
        self.assertEqual(len(mags), 512)

    @unittest.skipUnless(dsp.HAVE_NUMPY, "numpy not installed")
    def test_numpy_and_pure_python_paths_agree(self):
        """The two transforms must agree wherever a real signal could be.

        Only down to a floor, deliberately. Bins in the numerical dust - this
        tone's skirts reach -210 dBFS - differ between the two FFTs by float64
        rounding amplified by the log, and comparing those is testing the
        arithmetic of the C library rather than anything about this server. A
        real capture's noise floor is around -95 dBFS, so -150 is already far
        below anything that is ever reported.
        """
        samples = self._tone(64, self.FULL_SCALE)
        f_np, m_np = dsp.spectrum(samples, self.RATE, self.CENTER)
        with mock.patch.object(dsp, "HAVE_NUMPY", False):
            f_py, m_py = dsp.spectrum(samples, self.RATE, self.CENTER)

        self.assertEqual(len(f_np), len(f_py))
        for a, b in zip(f_np, f_py):
            self.assertAlmostEqual(a, b, delta=1e-3)

        compared = 0
        for a, b in zip(m_np, m_py):
            if max(a, b) < -150.0:
                continue
            self.assertAlmostEqual(a, b, delta=1e-6)
            compared += 1
        self.assertGreater(compared, 0, "no bins were above the comparison floor")

        # And the thing that actually matters: same peak, same place.
        self.assertAlmostEqual(max(m_np), max(m_py), delta=1e-9)
        self.assertEqual(f_np[m_np.index(max(m_np))], f_py[m_py.index(max(m_py))])


class TestNoiseFloor(unittest.TestCase):
    def test_median_odd(self):
        self.assertEqual(dsp.noise_floor_db([-90.0, -10.0, -80.0]), -80.0)

    def test_median_even(self):
        self.assertEqual(dsp.noise_floor_db([-90.0, -80.0, -70.0, -60.0]), -75.0)

    def test_one_loud_signal_does_not_move_it(self):
        floor = dsp.noise_floor_db([-90.0] * 100 + [0.0])
        self.assertAlmostEqual(floor, -90.0)

    def test_empty_is_nan_not_a_crash(self):
        self.assertTrue(math.isnan(dsp.noise_floor_db([])))


class TestFindPeaks(unittest.TestCase):
    def test_strongest_first(self):
        freqs = [0.0, 1e6, 2e6, 3e6]
        mags = [-50.0, -10.0, -30.0, -20.0]
        peaks = dsp.find_peaks(freqs, mags, limit=2, min_separation_hz=1.0)
        self.assertEqual([f for f, _ in peaks], [1e6, 3e6])

    def test_separation_thins_a_single_wide_signal(self):
        # Without thinning, one strong carrier fills the whole list with its
        # own skirts and nothing else is ever reported.
        # One carrier at 50 kHz with Gaussian skirts, spanning 100 kHz total.
        # A separation wider than the whole span must leave exactly one peak.
        freqs = [i * 1e3 for i in range(100)]
        mags = [-100.0 + 50.0 * math.exp(-((i - 50) ** 2) / 8.0) for i in range(100)]
        self.assertEqual(len(dsp.find_peaks(freqs, mags, limit=5,
                                            min_separation_hz=200e3)), 1)
        # ...and the one it keeps is the carrier itself, not a skirt bin.
        self.assertAlmostEqual(dsp.find_peaks(freqs, mags, limit=5,
                                              min_separation_hz=200e3)[0][0], 50e3)

    def test_limit_is_respected(self):
        freqs = [i * 1e6 for i in range(20)]
        mags = [-float(i) for i in range(20)]
        self.assertEqual(len(dsp.find_peaks(freqs, mags, limit=3,
                                            min_separation_hz=1.0)), 3)


class TestIqStatistics(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(dsp.iq_statistics([]), {"samples": 0})

    def test_full_scale_tone(self):
        n = 1024
        s = [2047.0 * complex(math.cos(2 * math.pi * 8 * i / n),
                              math.sin(2 * math.pi * 8 * i / n)) for i in range(n)]
        st = dsp.iq_statistics(s)
        self.assertEqual(st["samples"], n)
        self.assertAlmostEqual(st["rms"], 2047.0, delta=1.0)     # constant envelope
        self.assertAlmostEqual(st["rms_dbfs"], 0.0, delta=0.1)
        self.assertAlmostEqual(st["dc_offset_i"], 0.0, delta=0.1)

    def test_dc_offset_is_reported_and_excluded_from_rms(self):
        st = dsp.iq_statistics([complex(100.0, -50.0)] * 64)
        self.assertAlmostEqual(st["dc_offset_i"], 100.0, delta=0.01)
        self.assertAlmostEqual(st["dc_offset_q"], -50.0, delta=0.01)
        self.assertAlmostEqual(st["rms"], 0.0, delta=0.01)       # pure DC, no AC power

    def test_clipping_is_counted(self):
        st = dsp.iq_statistics([complex(2047.0, 0.0)] * 10 + [complex(1.0, 1.0)] * 10)
        self.assertEqual(st["clipped_samples"], 10)


class TestAsciiSpectrum(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(dsp.ascii_spectrum([], []), "(no data)")

    def test_output_is_bounded(self):
        freqs = [i * 1e3 for i in range(4096)]
        mags = [-80.0 + (i % 17) for i in range(4096)]
        out = dsp.ascii_spectrum(freqs, mags, width=64, height=12)
        lines = out.splitlines()
        self.assertLessEqual(len(lines), 16)
        self.assertTrue(all(len(line) < 200 for line in lines))


class TestToDac(unittest.TestCase):
    """Transmit full scale is the FULL 16-bit range, not the receive side's 12."""

    def test_scales_to_16_bit_full_scale(self):
        iq = [complex(1.0, 0.0), complex(-1.0, 0.0), complex(0.0, 1.0)]
        values, info = _to_dac(iq, 1.0)
        self.assertEqual(max(values), int(server.DAC_FULL_SCALE))
        self.assertEqual(info["clipped_values"], 0)

    def test_scale_halves_the_amplitude(self):
        iq = [complex(1.0, 0.0)]
        values, _ = _to_dac(iq, 0.5)
        self.assertAlmostEqual(max(values), server.DAC_FULL_SCALE / 2, delta=1)

    def test_everything_stays_in_range(self):
        iq = [complex(math.cos(i), math.sin(i)) for i in range(256)]
        values, _ = _to_dac(iq, 1.0)
        self.assertTrue(all(server.DAC_MIN <= v <= server.DAC_FULL_SCALE
                            for v in values))

    def test_all_zeros_is_refused_with_a_reason(self):
        with self.assertRaises(ValueError):
            _to_dac([complex(0, 0)] * 8, 1.0)


class TestLoadIq(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_int16_round_trip(self):
        p = self.path / "c.iq16"
        p.write_bytes(struct.pack("<4h", 1, 2, 3, 4))
        self.assertEqual(_load_iq(p, "int16"), [complex(1, 2), complex(3, 4)])

    def test_auto_detects_by_suffix(self):
        p = self.path / "c.iq16"
        p.write_bytes(struct.pack("<4h", 1, 2, 3, 4))
        self.assertEqual(_load_iq(p, "auto"), [complex(1, 2), complex(3, 4)])

    def test_complex64_round_trip(self):
        p = self.path / "c.cf32"
        a = array.array("f", [1.5, -2.5, 3.5, -4.5])
        if sys.byteorder != "little":
            a.byteswap()
        p.write_bytes(a.tobytes())
        self.assertEqual(_load_iq(p, "auto"), [complex(1.5, -2.5), complex(3.5, -4.5)])

    def test_wav_round_trip(self):
        p = self.path / "c.wav"
        with wave.open(str(p), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(struct.pack("<4h", 10, 20, 30, 40))
        self.assertEqual(_load_iq(p, "auto"), [complex(10, 20), complex(30, 40)])

    def test_mono_wav_is_refused_with_a_reason(self):
        p = self.path / "mono.wav"
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(struct.pack("<2h", 1, 2))
        with self.assertRaises(ValueError):
            _load_iq(p, "auto")

    def test_unknown_format_is_refused(self):
        p = self.path / "c.iq16"
        p.write_bytes(b"\x00\x00")
        with self.assertRaises(ValueError):
            _load_iq(p, "nonsense")

    def test_odd_trailing_bytes_do_not_crash(self):
        p = self.path / "odd.iq16"
        p.write_bytes(struct.pack("<4h", 1, 2, 3, 4) + b"\x07")
        self.assertEqual(_load_iq(p, "int16"), [complex(1, 2), complex(3, 4)])


class TestSigmfSidecar(unittest.TestCase):
    """The sidecar is the only place a capture's settings survive the session."""

    class FakeRadio:
        """Answers what the board would, and refuses one attribute on purpose."""
        def delivered_rate(self): return 3_000_000
        def converter_rate(self): return 24_000_000
        def rx_lo(self): return 900_000_000
        def read(self, dev, chan, attr, output=False):
            return {"hardwaregain": "71.000000 dB", "gain_control_mode": "slow_attack",
                    "rf_bandwidth": "18000000", "rssi": "120.75 dB"}[attr]

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_meta_path_pairs_with_data(self):
        self.assertEqual(sigmf.meta_path(pathlib.Path("a/b.sigmf-data")).name,
                         "b.sigmf-meta")

    def test_meta_path_handles_a_legacy_iq16(self):
        self.assertEqual(sigmf.meta_path(pathlib.Path("a/b.iq16")).name, "b.sigmf-meta")

    def test_describe_reads_the_board_not_the_request(self):
        g = sigmf.describe(self.FakeRadio(), 0, 1024)["global"]
        self.assertEqual(g["core:datatype"], "ci16_le")
        self.assertEqual(g["core:sample_rate"], 3_000_000)
        self.assertEqual(g["fishball:hardwaregain_db"], 71.0)
        self.assertEqual(g["fishball:rssi_db_below_fs"], 120.75)
        # delivered != converter, so the fabric decimator must be reported engaged
        self.assertEqual(g["fishball:fabric_decimator"], "engaged")

    def test_full_scale_is_the_twelve_bit_one(self):
        g = sigmf.describe(self.FakeRadio(), 0, 1024)["global"]
        self.assertEqual(g["fishball:full_scale"], 2047)
        self.assertIn("NOT 32768", g["fishball:scaling_note"])

    def test_channel_pair_one_is_rx2(self):
        g = sigmf.describe(self.FakeRadio(), 1, 1024)["global"]
        self.assertTrue(g["core:hw"].endswith("RX2"))

    def test_statistics_are_carried_with_dsp_key_names(self):
        stats = dsp.iq_statistics([complex(2047, 0), complex(-3, 4)])
        g = sigmf.describe(self.FakeRadio(), 0, 2, stats)["global"]
        self.assertEqual(g["fishball:clipped_samples"], 1)
        self.assertIn("clipping_warning", " ".join(g))

    def test_an_unreadable_attribute_is_absent_not_wrong(self):
        class Mute(self.FakeRadio):
            def read(self, *a, **k): raise RuntimeError("no")
        g = sigmf.describe(Mute(), 0, 1024)["global"]
        self.assertNotIn("fishball:hardwaregain_db", g)
        self.assertEqual(g["core:sample_rate"], 3_000_000)   # the rest still lands

    def test_written_sidecar_is_valid_json_beside_the_data(self):
        data = self.path / "c.sigmf-data"
        data.write_bytes(b"\x00" * 8)
        meta = sigmf.write(data, sigmf.describe(self.FakeRadio(), 0, 2))
        self.assertEqual(meta.parent, data.parent)
        self.assertEqual(json.loads(meta.read_text())["global"]["core:version"], "1.0.0")


class TestPruneTakesTheSidecar(unittest.TestCase):
    """Pruning the data and leaving the metadata describes a file that is gone."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.prev = os.environ.get("SDR_MCP_CAPTURE_DIR")
        os.environ["SDR_MCP_CAPTURE_DIR"] = self.dir.name

    def tearDown(self):
        if self.prev is None:
            os.environ.pop("SDR_MCP_CAPTURE_DIR", None)
        else:
            os.environ["SDR_MCP_CAPTURE_DIR"] = self.prev
        self.dir.cleanup()

    def test_sidecars_go_with_their_data(self):
        d = pathlib.Path(self.dir.name)
        for i in range(3):
            (d / f"c{i}.sigmf-data").write_bytes(b"\x00" * 8)
            (d / f"c{i}.sigmf-meta").write_text("{}")
            os.utime(d / f"c{i}.sigmf-data", (1000 + i, 1000 + i))
        self.assertEqual(server.prune_captures(keep=1), 2)
        left = sorted(p.name for p in d.iterdir())
        self.assertEqual(left, ["c2.sigmf-data", "c2.sigmf-meta"])


class TestSampleGpioPatternValidation(unittest.TestCase):
    """Validation runs before any I/O, so it is testable without a board.

    A cyclic buffer that is not a whole number of cycles produces a clock that
    stutters once per wrap - a fault that looks like hardware and is not.
    """

    def setUp(self):
        self.r = radio_mod.Radio(uri="ip:127.0.0.1")     # never connects

    def test_divider_must_be_at_least_one(self):
        with self.assertRaises(ValueError):
            self.r.sample_gpio_pattern(0, None, 8192)

    def test_buffer_must_hold_whole_cycles(self):
        with self.assertRaises(ValueError) as cm:
            self.r.sample_gpio_pattern(3, None, 8192)     # 8192 % 6 != 0
        self.assertIn("glitch", str(cm.exception))

    def test_buffer_must_hold_whole_frames(self):
        with self.assertRaises(ValueError):
            self.r.sample_gpio_pattern(2, 3000, 8192)     # 8192 % 3000 != 0

    def test_frame_every_must_be_positive(self):
        with self.assertRaises(ValueError):
            self.r.sample_gpio_pattern(2, 0, 8192)


class TestDescribeErrors(unittest.TestCase):
    """A file problem must not be reported as "cannot reach the radio"."""

    def test_file_errors_say_file(self):
        from fishball_sdr_mcp import errors
        for exc in (FileNotFoundError("no such file"), PermissionError("denied"),
                    IsADirectoryError("is a dir")):
            self.assertIn("File problem", errors.describe(exc))

    def test_network_errors_say_unreachable(self):
        from fishball_sdr_mcp import errors
        self.assertIn("Cannot reach the radio",
                      errors.describe(ConnectionRefusedError("refused")))

    def test_value_errors_are_invalid_requests(self):
        from fishball_sdr_mcp import errors
        self.assertIn("Invalid request", errors.describe(ValueError("bad")))


class TestAdvertisedToolsMatchTheList(unittest.TestCase):
    """The smoke test's EXPECTED_TOOLS must be the tools the server registers.

    This lived only in the smoke test, as a count, and drifted: a commit added
    sdr_rfid_field without touching the number, and CI went red on four pushes
    for arithmetic rather than for anything wrong with the server. Checking it
    here means the drift is caught in a tenth of a second, and named.
    """

    def test_registered_tools_are_exactly_the_expected_set(self):
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
        import smoke_test

        registered = {t.name for t in server.server._tool_manager.list_tools()}
        self.assertEqual(registered, smoke_test.EXPECTED_TOOLS)


class TestTransmitChannelIsRequired(unittest.TestCase):
    """A transmit tool must be told which port to key.

    It defaulted to "both", which drives TX1 AND TX2 when a caller names neither -
    the same defect tools/tx-idle-cases/tone.py had in the devkit, fixed there by
    making the channel required. Decided 2026-09-30: the same here. The advertised
    schema is checked, since that is what a client sees.
    """

    def test_every_transmit_tool_requires_channel(self):
        tools = {t.name: t for t in server.server._tool_manager.list_tools()}
        for name in ("sdr_tx_tone", "sdr_transmit_iq", "sdr_transmit_waveform"):
            with self.subTest(tool=name):
                schema = tools[name].parameters
                self.assertIn("channel", schema.get("required", []))
                self.assertNotIn("default", schema["properties"]["channel"])


class TestSkillFrontmatterParses(unittest.TestCase):
    """SKILL.md's YAML frontmatter must parse, and it silently did not.

    A plain YAML scalar cannot contain a colon followed by a space: the parser
    reads the second colon as another mapping key and gives up on the block.
    The description here is one long sentence, and an appositive written
    "facts a server author keeps needing: this board has ..." broke it at
    column 445 with "mapping values are not allowed in this context".

    Nothing failed loudly. The file was still valid Markdown, the server still
    ran, CI was still green - the skill just did not load, which is invisible
    until you notice the rules are not being followed. The sibling repo writes
    the same appositive with a spaced hyphen, which is why its frontmatter has
    never had this problem.

    Checked without PyYAML because this file is standard library only. That
    means a plain-scalar check rather than a real parse, so it covers the
    defect that actually happened, not every way YAML can be malformed.
    """

    KEY = re.compile(r"^(\s*)([A-Za-z_][\w-]*): (.*)$")

    def test_no_bare_colon_in_an_unquoted_value(self):
        skills = sorted(pathlib.Path(__file__).resolve().parent.parent.rglob("SKILL.md"))
        self.assertTrue(skills, "no SKILL.md found - has the skill moved?")
        for skill in skills:
            lines = skill.read_text().splitlines()
            self.assertEqual(lines[0].strip(), "---", f"{skill} has no frontmatter")
            end = lines.index("---", 1)
            for n, line in enumerate(lines[1:end], start=2):
                m = self.KEY.match(line)
                if not m:
                    continue
                value = m.group(3)
                # Quoted and block scalars may hold anything; only a plain
                # scalar is ambiguous to the parser.
                if value[:1] in ('"', "'", "|", ">", "[", "{", ""):
                    continue
                col = value.find(": ")
                if col != -1:
                    self.fail(
                        f"{skill.name} line {n}, key {m.group(2)!r}: unquoted value "
                        f"contains a colon-space at column {len(line) - len(value) + col + 1}, "
                        f"which ends the scalar. Use ' - ' instead, or quote the value.\n"
                        f"  ...{value[max(0, col - 40):col + 40]}..."
                    )


# _to_dac and _load_iq are module-private helpers in server.py; bind them once
# here rather than reaching through the module in every test.
_to_dac = server._to_dac
_load_iq = server._load_iq


class TestTxSafetyGate(unittest.TestCase):
    """The band and power rules, and how an override is decided. TypeSafe is
    mocked: these must pass offline, and must not spend API calls."""

    def setUp(self):
        from fishball_sdr_mcp import txgate
        self.g = txgate
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("TYPESAFE_API_KEY", None)

    def test_in_band_low_power_passes(self):
        self.assertTrue(self.g.check("x", 433.92e6, 433.92e6, -30, 0.5, None).allowed)

    def test_span_leaving_the_band_is_flagged(self):
        # 433.92 MHz +/- 1 MHz runs past 434.79 MHz.
        self.assertFalse(self.g.check("x", 432.92e6, 434.92e6, -30, 0.5, None).allowed)

    def test_over_band_power_is_flagged(self):
        d = self.g.check("x", 433.92e6, 433.92e6, 0, 1.0, None)
        self.assertFalse(d.allowed)
        self.assertIn("+10 dBm", d.message)

    def test_power_estimate(self):
        self.assertAlmostEqual(self.g.estimate_dbm(-10, 0.5), 19 - 10 - 6.0206, places=3)
        self.assertEqual(self.g.estimate_dbm(0, 0), -math.inf)

    def test_fm_band_refused_without_override(self):
        self.assertFalse(self.g.check("x", 100e6, 100e6, -30, 0.5, None).allowed)
        self.assertFalse(self.g.check("x", 100e6, 100e6, -30, 0.5, "   ").allowed)

    def test_override_without_key_is_taken_unchecked(self):
        d = self.g.check("x", 100e6, 100e6, -30, 0.5, "cabled")
        self.assertTrue(d.allowed)
        self.assertIn("UNCHECKED", d.log_line)

    def test_override_with_key_follows_typesafe(self):
        os.environ["TYPESAFE_API_KEY"] = "k"
        cases = [  # (answers, accepted)
            (dict(conducted=0.97, shielded=0.0, licensed=0.0, radiates=0.02), True),
            (dict(conducted=0.97, shielded=0.0, licensed=0.0, radiates=0.9), False),
            (dict(conducted=0.1, shielded=0.95, licensed=0.0, radiates=0.1), True),
            (dict(conducted=0.0, shielded=0.0, licensed=0.9, radiates=0.9), True),
            (dict(conducted=0.03, shielded=0.01, licensed=0.02, radiates=0.4), False),
        ]
        for answers, accepted in cases:
            reply = {"model": "jev-test",
                     "answers": {k: {"type": "noul", "noul": v} for k, v in answers.items()}}
            resp = mock.MagicMock()
            resp.__enter__.return_value.read.return_value = json.dumps(reply).encode()
            with mock.patch("urllib.request.urlopen", return_value=resp) as urlopen:
                d = self.g.check("x", 100e6, 100e6, -30, 0.5, "some reason")
            self.assertEqual(d.allowed, accepted, answers)
            req = urlopen.call_args[0][0]
            self.assertEqual(json.loads(req.data)["state"]["override_reason"], "some reason")
            self.assertEqual(req.get_header("Authorization"), "Bearer k")

    def test_typesafe_unreachable_refuses(self):
        import urllib.error
        os.environ["TYPESAFE_API_KEY"] = "k"
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError("down")):
            d = self.g.check("x", 100e6, 100e6, -30, 0.5, "cabled into a load")
        self.assertFalse(d.allowed)
        self.assertIn("service failure", d.message)

    def test_force_overrules_without_a_reason(self):
        d = self.g.check("x", 100e6, 100e6, -30, 0.5, None, force=True)
        self.assertTrue(d.allowed)
        self.assertTrue(d.message.startswith("WARNING"))
        self.assertIn("FORCED", d.log_line)

    def test_force_overrules_a_typesafe_rejection_and_an_outage(self):
        import urllib.error
        os.environ["TYPESAFE_API_KEY"] = "k"
        reply = {"model": "jev-test", "answers": {
            k: {"type": "noul", "noul": 0.02} for k in
            ("conducted", "shielded", "licensed", "radiates")}}
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(reply).encode()
        with mock.patch("urllib.request.urlopen", return_value=resp):
            d = self.g.check("x", 100e6, 100e6, -30, 0.5, "because", force=True)
        self.assertTrue(d.allowed)
        self.assertIn("REJECTED", d.log_line)          # the verdict is still recorded
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError("down")):
            self.assertTrue(self.g.check("x", 100e6, 100e6, -30, 0.5, "because",
                                         force=True).allowed)

    def test_force_changes_nothing_in_band(self):
        d = self.g.check("x", 433.92e6, 433.92e6, -30, 0.5, None, force=True)
        self.assertTrue(d.allowed)
        self.assertEqual(d.message, "")

    def test_in_band_never_calls_typesafe(self):
        os.environ["TYPESAFE_API_KEY"] = "k"
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.g.check("x", 868e6, 868e6, -40, 0.5, "whatever")
        urlopen.assert_not_called()


R1_MODEL = "FISH Ball PlutoSDR Rev.A (Z7020-AD9361)"
R2_MODEL = "FISH Ball PlutoSDR R2 (Z7020/AD9361)"


def _radio_reporting(model: str, kernel: str = "6.12.0") -> "radio_mod.Radio":
    """A Radio that believes it has read this context, and never connects."""
    r = radio_mod.Radio(uri="ip:127.0.0.1")
    r._devices = {}
    r._context_attrs = {"hw_model": model, "local,kernel": kernel,
                        "fw_version": "test"}
    return r


class TestBoardProfiles(unittest.TestCase):
    """The two boards answer the same IIO names and differ where it can hurt."""

    def test_the_two_released_models_are_told_apart(self):
        self.assertEqual(boards.identify(R1_MODEL).key, "r1")
        self.assertEqual(boards.identify(R2_MODEL).key, "r2")

    def test_anything_else_is_unknown_and_says_so(self):
        for model in ("Analog Devices PlutoSDR Rev.B (Z7010-AD9364)", "", None):
            b = boards.identify(model)
            self.assertEqual(b.key, "unknown")
            self.assertFalse(b.has_own_estimate)
            self.assertIn("neither", b.caveat)

    def test_r2_header_is_not_the_r1s(self):
        r1, r2 = boards.R1, boards.R2
        self.assertEqual((r1.header_volts, r2.header_volts), (3.3, 1.8))
        self.assertEqual([p.jp5_pin for p in r1.sample_gpio], [7, 9, 11, 13])
        self.assertEqual([p.jp5_pin for p in r2.sample_gpio], [7, 9, 11, 13])
        self.assertEqual([p.ball for p in r2.sample_gpio], ["M19", "M20", "M21", "M22"])
        self.assertEqual([p.ball for p in r1.sample_gpio], ["V10", "U9", "U10", "T9"])
        self.assertEqual(r1.ground_pins, (2, 20))
        self.assertEqual(r2.ground_pins, (2, 22, 24))
        self.assertIn("5 V", r2.header)

    def test_r2_is_assumed_louder_and_never_called_measured(self):
        self.assertTrue(boards.R1.has_own_estimate)
        self.assertFalse(boards.R2.has_own_estimate)
        # Neither board's output has been metered; no profile may say it was.
        for b in (boards.R1, boards.R2):
            self.assertNotIn("measured output", b.power_label + b.caveat)
        self.assertAlmostEqual(boards.R2.full_scale_dbm - boards.R1.full_scale_dbm, 7.5)
        self.assertGreater(boards.R2.leak_margin_db, 0)

    def test_sysfs_gpio_numbers_follow_the_kernel(self):
        self.assertEqual([boards.sysfs_gpio(i, "6.12.0-g947298737646-dirty")
                          for i in range(4)], [584, 585, 586, 587])
        self.assertEqual([boards.sysfs_gpio(i, "5.15.0-175882-g1a2b3c")
                          for i in range(4)], [978, 979, 980, 981])
        self.assertIsNone(boards.sysfs_gpio(0, ""))
        self.assertEqual(boards.firmware_family("6.12.0"), "modern")
        self.assertEqual(boards.firmware_family("5.15.0"), "factory")
        self.assertEqual(boards.firmware_family(None), "unknown")

    def test_grounds_read_as_a_sentence(self):
        self.assertEqual(boards.R1.grounds, "2 or 20")
        self.assertEqual(boards.R2.grounds, "2, 22 or 24")


class TestSampleGpioReportsTheBoardThatAnswered(unittest.TestCase):
    def _pins(self, model, kernel):
        r = _radio_reporting(model, kernel)
        with mock.patch.object(r, "read_dev", return_value="0"):
            return r.sample_gpio()

    def test_r1_on_the_modern_kernel(self):
        out = self._pins(R1_MODEL, "6.12.0")
        self.assertEqual(out["header_volts"], 3.3)
        pin = out["pins"]["sample_gpio[0]"]
        self.assertEqual((pin["header_net"], pin["fpga_ball"], pin["linux_gpio"],
                          pin["gpio_line"]), ("3V3_IO1", "V10", 584, "gpiochip0 72"))

    def test_r2_gets_its_own_table(self):
        out = self._pins(R2_MODEL, "6.12.0")
        self.assertEqual(out["board"], "PlutoSky R2")
        self.assertEqual(out["header_volts"], 1.8)
        self.assertEqual(out["ground_pins"], [2, 22, 24])
        self.assertFalse(out["tested_on_this_board"])
        self.assertEqual(out["pins"]["sample_gpio[3]"]["header_net"], "EXT_IO5_N")
        self.assertEqual(out["pins"]["sample_gpio[3]"]["fpga_ball"], "M22")

    def test_factory_kernel_keeps_the_old_numbers(self):
        out = self._pins(R1_MODEL, "5.15.0")
        self.assertEqual(out["pins"]["sample_gpio[1]"]["linux_gpio"], 979)


class TestGateUsesTheBoardsPower(unittest.TestCase):
    """2.4 GHz, -5 dB, full scale: +14 dBm on an R1, under the 20 dBm limit.
    The same settings on an R2 are taken as +21.5 dBm and must be refused."""

    def setUp(self):
        from fishball_sdr_mcp import txgate
        self.g = txgate
        self._env = os.environ.pop("TYPESAFE_API_KEY", None)

    def tearDown(self):
        if self._env is not None:
            os.environ["TYPESAFE_API_KEY"] = self._env

    def test_r1_passes_and_r2_is_refused(self):
        args = ("transmit a tone", 2440e6, 2440e6, -5.0, 1.0, None)
        self.assertTrue(self.g.check(*args).allowed)
        r2 = boards.R2
        d = self.g.check(*args, full_scale_dbm=r2.full_scale_dbm,
                         power_label=r2.power_label)
        self.assertFalse(d.allowed)
        self.assertIn("+21.5 dBm", d.message)
        self.assertIn("assumed upper bound", d.message)

    def test_the_server_gate_asks_the_board(self):
        with mock.patch.object(server, "_radio", _radio_reporting(R2_MODEL)):
            d = server._gate("transmit a tone", 2440e6, 2440e6, -5.0, 1.0, None, False)
            self.assertFalse(d.allowed)
            note = server._gate_note(d, "x")
            self.assertIn("PlutoSky R2", note)
            self.assertIn("not been measured", note)
        with mock.patch.object(server, "_radio", _radio_reporting(R1_MODEL)):
            self.assertTrue(server._gate("transmit a tone", 2440e6, 2440e6,
                                         -5.0, 1.0, None, False).allowed)


class TestTxGainReadsBackThePortItSet(unittest.TestCase):
    def test_channel_one_reads_channel_one(self):
        r = _radio_reporting(R1_MODEL)
        reads = []
        with mock.patch.object(r, "write"), \
             mock.patch.object(r, "read", side_effect=lambda d, ch, a, output=False:
                               (reads.append(ch), "-30.000000 dB")[1]):
            r.set_tx_gain(-30.0, channel="1")
        self.assertEqual(reads, ["voltage1"])


class TestMdnsReply(unittest.TestCase):
    """A reply as avahi sends it: PTR answer, SRV and A in the additionals,
    names compressed. The board is found by the SRV target, whatever it was
    renamed to."""

    @staticmethod
    def _name(labels):
        return b"".join(bytes([len(x)]) + x.encode() for x in labels) + b"\x00"

    def _reply(self):
        svc = self._name(["_iio", "_tcp", "local"])                  # at offset 12
        head = struct.pack("!6H", 0, 0x8400, 0, 1, 0, 2)
        inst = b"\x17iiod on fishball-lab-42" + b"\xc0\x0c"           # -> service
        ptr = svc + struct.pack("!HHIH", 12, 1, 10, len(inst)) + inst
        host = self._name(["fishball-lab-42", "local"])
        host_at = 12 + len(ptr) + 2 + 10 + 6
        srv_rdata = struct.pack("!HHH", 0, 0, 30431) + host
        srv = b"\xc0" + bytes([12 + len(svc) + 10]) \
            + struct.pack("!HHIH", 33, 1, 10, len(srv_rdata)) + srv_rdata
        a = b"\xc0" + bytes([host_at]) + struct.pack("!HHIH", 1, 1, 10, 4) \
            + bytes([192, 168, 129, 77])
        return head + ptr + srv + a

    def test_srv_target_and_its_address(self):
        self.assertEqual(radio_mod.parse_mdns_reply(self._reply()),
                         [("fishball-lab-42.local", "192.168.129.77")])

    def test_garbage_is_empty_not_a_crash(self):
        self.assertEqual(radio_mod.parse_mdns_reply(b""), [])
        self.assertEqual(radio_mod.parse_mdns_reply(b"\x00" * 11), [])
        self.assertEqual(radio_mod.parse_mdns_reply(self._reply()[:40]), [])
        looping = struct.pack("!6H", 0, 0, 0, 1, 0, 0) + b"\xc0\x0c"
        self.assertEqual(radio_mod.parse_mdns_reply(looping), [])


class TestIiodVersion(unittest.TestCase):
    """VERSION is the one reply with no length line. Parsed as a normal reply,
    '0.26.v0.26' was read as a byte count and the call raised on every board."""

    def test_reads_the_bare_line(self):
        import io
        c = Iiod("127.0.0.1")
        c._sock = object()                      # looks connected; never used
        c._f = mock.Mock()
        c._f.readline.return_value = b"0.26.v0.26\n"
        self.assertEqual(c.version(), "0.26.v0.26")
        c._f.write.assert_called_once_with(b"VERSION\r\n")


class TestStatusNamesTheBoard(unittest.TestCase):
    def test_board_row(self):
        from fishball_sdr_mcp import formatting
        s = {"board": "PlutoSky R2", "hw_model": R2_MODEL, "fw_version": "v0.2",
             "kernel": "6.12.0", "rx_lo_hz": 1, "converter_rate_hz": 1,
             "delivered_rate_hz": 1, "fpga_filter_engaged": False,
             "fpga_decimation": 1, "rf_bandwidth_hz": 1, "hardwaregain_db": "1",
             "gain_control_mode": "manual", "rssi": "1", "temperature_c": 1,
             "ensm_mode": "fdd", "rx_path_rates": ""}
        self.assertIn("**PlutoSky R2**", formatting.status_markdown(s))


if __name__ == "__main__":
    unittest.main(verbosity=2)
