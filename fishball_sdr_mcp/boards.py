"""Which board is on the other end, and what differs between them.

Two boards run this firmware family and answer the same IIO names:

    PlutoSky R1   hw_model "FISH Ball PlutoSDR Rev.A (Z7020-AD9361)"
    PlutoSky R2   hw_model "FISH Ball PlutoSDR R2 (Z7020/AD9361)"

The radio side is the same - same AD9361, same device and channel names, same
transmit mute - so the tools need no branch for tuning, capturing or
transmitting. What differs is the hardware around it, and three of those
differences reach a caller:

1. The JP5 header. The R1's four sample-locked pins are 3.3 V; the R2's are
   1.8 V on different nets and balls, on a longer header whose pin 1 is 5 V.
   Reporting the R1's table on an R2 invites a 3.3 V harness onto 1.8 V pins.
2. Transmit power. The R1's +19 dBm at full scale is an estimate - the
   devkit self-test's, scaled from a quiet measurement and capped at the PA's
   compression point; nobody has metered it. The R2 has no estimate of its
   own, and its TX-to-RX loop shows about 7.5 dB more gain than the R1's. The
   safety gate therefore assumes the R2 can be that much louder.
3. The TX-to-RX leak the cabling probe compares against, for the same reason.

The board is recognised from hw_model in the IIO context, which the device
tree sets. Anything else - a stock ADALM-Pluto, an older build - is "unknown"
and gets the R1's numbers, named as such, rather than a guess presented as fact.
"""

from __future__ import annotations

from dataclasses import dataclass

# The R1's estimated conducted output at 0 dB TX attenuation and full scale.
# An estimate, never metered: see the skill's references/sdr-hardware.md.
R1_FULL_SCALE_DBM = 19.0
# How much more gain the R2's TX->RX loop shows than the R1's, both channels
# (devkit selftest --loopback, 2026-11-21). Whether it is in the transmitter or
# the receiver is not known, so the gate books all of it to the transmitter.
R2_EXTRA_LOOP_GAIN_DB = 7.5


@dataclass(frozen=True)
class Pin:
    net: str
    jp5_pin: int
    ball: str


@dataclass(frozen=True)
class Board:
    key: str                    # "r1", "r2" or "unknown"
    name: str
    header_volts: float
    header: str                 # one line describing JP5
    sample_gpio: tuple[Pin, ...]
    ground_pins: tuple[int, ...]
    full_scale_dbm: float       # what the safety gate assumes at 0 dB, full scale
    has_own_estimate: bool      # False: the number is borrowed or assumed
    power_label: str            # how the gate words that number
    leak_margin_db: float       # added to the R1's measured TX->RX leak ceilings
    caveat: str = ""            # what is not established on this board

    @property
    def grounds(self) -> str:
        pins = [str(p) for p in self.ground_pins]
        return (" or ".join(pins) if len(pins) < 3
                else ", ".join(pins[:-1]) + " or " + pins[-1])


R1 = Board(
    key="r1",
    name="PlutoSky R1",
    header_volts=3.3,
    header="JP5 is 2x10; the four pins are 3.3 V (LVCMOS33)",
    sample_gpio=(Pin("3V3_IO1", 7, "V10"), Pin("3V3_IO2", 9, "U9"),
                 Pin("3V3_IO3", 11, "U10"), Pin("3V3_IO4", 13, "T9")),
    ground_pins=(2, 20),
    full_scale_dbm=R1_FULL_SCALE_DBM,
    has_own_estimate=True,
    power_label="estimated output",
    leak_margin_db=0.0,
)

R2 = Board(
    key="r2",
    name="PlutoSky R2",
    header_volts=1.8,
    header=("JP5 is 2x12; the four pins are 1.8 V, and PIN 1 IS 5 V - an R1 "
            "harness or a 3.3 V signal does not belong on it"),
    sample_gpio=(Pin("EXT_IO3_P", 7, "M19"), Pin("EXT_IO3_N", 9, "M20"),
                 Pin("EXT_IO5_P", 11, "M21"), Pin("EXT_IO5_N", 13, "M22")),
    ground_pins=(2, 22, 24),
    full_scale_dbm=R1_FULL_SCALE_DBM + R2_EXTRA_LOOP_GAIN_DB,
    has_own_estimate=False,
    power_label="output, taken as the R2's assumed upper bound,",
    leak_margin_db=8.0,
    caveat=("The R2's transmit power has not been measured. Its TX-to-RX loop "
            f"shows about {R2_EXTRA_LOOP_GAIN_DB:g} dB more gain than the R1's, "
            f"so power figures here assume up to "
            f"{R1_FULL_SCALE_DBM + R2_EXTRA_LOOP_GAIN_DB:+.1f} dBm at full "
            "output rather than the R1's estimated "
            f"{R1_FULL_SCALE_DBM:+.0f} dBm. The sample-locked JP5 outputs are "
            "untested on the R2."),
)


def _unknown(hw_model: str) -> Board:
    shown = hw_model or "no hw_model reported"
    return Board(
        key="unknown",
        name="unrecognised board",
        header_volts=R1.header_volts,
        header=R1.header + " (the R1's; this board was not recognised)",
        sample_gpio=R1.sample_gpio,
        ground_pins=R1.ground_pins,
        full_scale_dbm=R1.full_scale_dbm,
        has_own_estimate=False,
        power_label="output, estimated with the R1's figure,",
        leak_margin_db=0.0,
        caveat=(f"The board reports '{shown}', which is neither the PlutoSky R1 "
                "nor the R2. Header pins and power figures below are the R1's "
                "and may not apply; check the board before relying on them."),
    )


def identify(hw_model: str | None) -> Board:
    """The board profile for an IIO context's hw_model."""
    model = (hw_model or "").strip()
    low = model.lower()
    if "fish ball" in low or "fishball" in low:
        # "PlutoSDR R2" on the R2; "Rev.A" on the R1, which is also what every
        # devkit build before the R2 existed reports.
        if " r2" in low:
            return R2
        return R1
    return _unknown(model)


def firmware_family(kernel: str | None) -> str:
    """'modern' (Linux 6.x, Debian), 'factory' (5.15, Buildroot) or 'unknown'.

    From the kernel release in the IIO context (local,kernel). It matters to a
    caller in one place: sysfs GPIO numbers moved between the two.
    """
    k = (kernel or "").strip()
    major = k.split(".", 1)[0]
    if not major.isdigit():
        return "unknown"
    return "modern" if int(major) >= 6 else "factory"


# gpiochip0's sysfs base: 906 on the 5.15 factory kernel, 512 on 6.12. The four
# pins are EMIO 18-21, lines 72-75 of gpiochip0 on both, so the libgpiod line
# and the line NAME (sample_gpio0..3) are the stable way to address them.
SAMPLE_GPIO_FIRST_LINE = 72
_SYSFS_BASE = {"modern": 512, "factory": 906}


def sysfs_gpio(index: int, kernel: str | None) -> int | None:
    """The sysfs number of sample_gpio<index>, or None if the kernel is unknown."""
    base = _SYSFS_BASE.get(firmware_family(kernel))
    return None if base is None else base + SAMPLE_GPIO_FIRST_LINE + index
