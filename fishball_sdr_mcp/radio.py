"""Radio operations for the PlutoSky R1 and R2, built on the raw IIOD client.

Both boards answer the same device and channel names, so nothing here branches
on the board for tuning, capturing or transmitting. What does differ - header
pins, transmit power, the leak the cabling probe compares against - lives in
boards.py and is looked up from the board's own hw_model.

Devices are resolved by NAME rather than by the iio:deviceN ids, because those
ids depend on probe order and shift between firmware builds. Names
(ad9361-phy, cf-ad9361-lpc, ...) are stable.
"""

from __future__ import annotations

import math
import os
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from . import boards, errors
from .iiod import DEFAULT_PORT, Iiod, IiodError, mask_for

PHY = "ad9361-phy"
RX = "cf-ad9361-lpc"              # the ADC capture device
TX = "cf-ad9361-dds-core-lpc"     # DAC buffer + DDS tone generators
XADC = "xadc"

RX_LO = "altvoltage0"
TX_LO = "altvoltage1"

# The AD9361's own tuning range. Anything outside this the chip will refuse.
LO_MIN_HZ = 70_000_000
LO_MAX_HZ = 6_000_000_000

# Most attenuation the AD9361 TX chain offers. The board's device tree boots it
# at only -10 dB (adi,tx-attenuation-mdB = 10000).
TX_ATTEN_MAX_DB = -89.75
# How hard the setup probe transmits. About -41 dBm at the port on an R1 with
# the PA fitted: loud enough to find a cable through a 50 dB pad, quiet enough
# to be meaningless into an antenna and 44 dB under what the receive port
# survives. An R2's output is unmeasured; boards.py assumes up to 7.5 dB more.
PROBE_ATTEN_DB = 60.0


def _env_uri() -> str:
    # A NAME, not an address. The board announces itself over mDNS, and the
    # address a router gives it moves; 192.168.2.1 is only right when a USB
    # cable is the path, and it is a private address other things use too - a
    # VPN routing it elsewhere is enough to send every request to a stranger.
    return os.environ.get("SDR_MCP_URI", "ip:fishball.local")


def _host_from_uri(uri: str) -> tuple[str, int]:
    if uri.startswith("ip:"):
        uri = uri[3:]
    if ":" in uri and not uri.startswith("["):
        host, _, port = uri.rpartition(":")
        return host, int(port)
    return uri, DEFAULT_PORT


# Names a board may answer to. fishball is the devkit's default hostname (R1
# and R2 alike, so two fresh boards on one network collide on it); the -r1 and
# -r2 forms are what owners of both tend to rename them to; pluto is what an
# unpatched rootfs inherited from the ADALM-Pluto. Names are cheap to try and
# are the only thing that keeps working when DHCP moves the address.
BOARD_NAMES = ("fishball.local", "fishball-r1.local", "fishball-r2.local",
               "Fishball7020.local", "pluto.local")
USB_ADDRESS = "192.168.2.1"


def _dns_name(packet: bytes, pos: int) -> tuple[str, int]:
    """Decode a DNS name at pos, following compression. Returns (name, next)."""
    labels: list[str] = []
    end = None
    for _ in range(64):                         # a loop of pointers must end
        if pos >= len(packet):
            raise ValueError("truncated DNS name")
        n = packet[pos]
        if n == 0:
            pos += 1
            break
        if n & 0xC0 == 0xC0:
            if pos + 1 >= len(packet):
                raise ValueError("truncated DNS pointer")
            if end is None:
                end = pos + 2
            pos = ((n & 0x3F) << 8) | packet[pos + 1]
            continue
        labels.append(packet[pos + 1:pos + 1 + n].decode("utf-8", "replace"))
        pos += 1 + n
    else:
        raise ValueError("DNS name does not terminate")
    return ".".join(labels), (end if end is not None else pos)


def parse_mdns_reply(packet: bytes) -> list[tuple[str, str | None]]:
    """(hostname, IPv4 address or None) for every SRV target in an mDNS reply."""
    import struct
    if len(packet) < 12:
        return []
    _id, _flags, qd, an, ns, ar = struct.unpack("!6H", packet[:12])
    pos = 12
    targets: list[str] = []
    addresses: dict[str, str] = {}
    try:
        for _ in range(qd):
            _, pos = _dns_name(packet, pos)
            pos += 4
        for _ in range(an + ns + ar):
            name, pos = _dns_name(packet, pos)
            rtype, _cls, _ttl, rdlen = struct.unpack("!HHIH", packet[pos:pos + 10])
            pos += 10
            if rtype == 33 and rdlen > 6:                       # SRV
                target, _ = _dns_name(packet, pos + 6)
                if target not in targets:
                    targets.append(target)
            elif rtype == 1 and rdlen == 4:                     # A
                addresses[name.lower()] = ".".join(str(x) for x in packet[pos:pos + 4])
            pos += rdlen
    except (ValueError, struct.error):
        pass                                    # use whatever parsed before the damage
    return [(t, addresses.get(t.lower())) for t in targets]


def mdns_browse(service: str = "_iio._tcp.local", wait: float = 1.2) -> list[str]:
    """Hosts announcing an IIO service on the local network, by name or address.

    Every board announces iiod as _iio._tcp, whatever it has been renamed to,
    so this finds a board the name list does not know. One multicast question
    with the unicast-reply bit set, from an ordinary port: no mDNS library, and
    no need to own port 5353. Quiet on failure - it is one source among several.
    """
    import socket
    import struct
    query = struct.pack("!6H", 0, 0, 1, 0, 0, 0)
    for label in service.split("."):
        query += bytes([len(label)]) + label.encode()
    query += b"\x00" + struct.pack("!HH", 12, 0x8001)           # PTR, IN + unicast reply
    hosts: list[str] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return hosts
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        sock.sendto(query, ("224.0.0.251", 5353))
        deadline = time.monotonic() + wait
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            sock.settimeout(left)
            try:
                packet, (source, _port) = sock.recvfrom(9000)
            except OSError:
                break
            found = parse_mdns_reply(packet)
            # The name where there is one - it survives an address change - and
            # the sender's address when the reply could not be read.
            for name, _addr in found or [("", None)]:
                host = name or source
                if host not in hosts:
                    hosts.append(host)
    except OSError:
        pass
    finally:
        sock.close()
    return hosts


def arp_neighbours() -> list[str]:
    """IPv4 addresses this machine has recently talked to, on any platform."""
    import re
    import subprocess
    for cmd in (["ip", "neigh"], ["arp", "-an"], ["arp", "-a"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except Exception:
            continue                            # not on this platform; try the next
        found = []
        for line in out.splitlines():
            if "incomplete" in line.lower() or "FAILED" in line:
                continue                        # asked, never answered
            m = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", line)
            if m and not m.group(1).startswith(("224.", "239.", "255.")) \
                    and not m.group(1).endswith(".255"):
                found.append(m.group(1))
        if found:
            return found
    return []


def find_boards(extra: list[str] | None = None) -> list[dict]:
    """Which boards actually answer IIOD, and which board each one is.

    The server defaults to the name fishball.local. If the board was renamed,
    or two boards are on the network, the only symptom is a connection error
    that says nothing about where to look. Try the obvious places and report
    what answered - one entry per BOARD, however many names and addresses reach
    it - so the fix is "set SDR_MCP_URI to this" rather than a hunt.
    """
    current, _ = _host_from_uri(_env_uri())
    candidates: list[str] = [current, *BOARD_NAMES, USB_ADDRESS]
    candidates += mdns_browse()
    if extra:
        candidates.extend(extra)
    candidates += arp_neighbours()

    seen: list[str] = []
    for host in candidates:
        if host and host.rstrip(".").lower() not in [s.lower() for s in seen]:
            seen.append(host.rstrip("."))
    # Bounded: a LAN with dozens of stale ARP neighbours must not turn this
    # into a minutes-long crawl. The default, the names and what mDNS found
    # come first, so the cap only ever drops distant strangers.
    seen = seen[:24]

    def probe(host: str) -> dict | None:
        # Resolution happens in here, on purpose: a .local name that nothing
        # answers to can block for seconds, and resolving the list up front
        # made every search pay that once per name.
        try:
            with Iiod(host, DEFAULT_PORT, timeout=1.5) as c:
                address = c.peer_address() or host
                xml = c.context_xml()
            attrs = {a.get("name"): a.get("value", "")
                     for a in ET.fromstring(xml).iter("context-attribute")}
            return {"host": host, "address": address, "attrs": attrs}
        except Exception:
            return None

    from concurrent.futures import ThreadPoolExecutor, as_completed
    answers: list[dict] = []
    pool = ThreadPoolExecutor(max_workers=12)
    try:
        futures = [pool.submit(probe, h) for h in seen]
        try:
            for fut in as_completed(futures, timeout=8.0):
                r = fut.result()
                if r:
                    answers.append(r)
        except Exception:
            pass                        # deadline hit: report what answered
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    def rank(host: str) -> tuple:
        # Which of a board's routes to recommend: the one in use, then a name
        # (it survives DHCP), then a LAN address, and the USB address last - it
        # is the same on every board, so it cannot tell two of them apart.
        is_ip = host.replace(".", "").isdigit()
        return (host != current, is_ip, host == USB_ADDRESS, seen.index(host))

    by_board: dict[str, list[dict]] = {}
    for a in answers:
        key = a["attrs"].get("hw_serial") or a["address"]
        by_board.setdefault(key, []).append(a)

    found = []
    for serial, routes in by_board.items():
        routes.sort(key=lambda a: rank(a["host"]))
        attrs = routes[0]["attrs"]
        model = attrs.get("hw_model", "")
        uris = []
        for a in routes:
            if f"ip:{a['host']}" not in uris:
                uris.append(f"ip:{a['host']}")
        found.append({
            "uri": uris[0],
            "also_at": uris[1:],
            "addresses": sorted({a["address"] for a in routes}),
            "board": boards.identify(model).name,
            "hw_model": model or "unknown",
            "fw_version": attrs.get("fw_version", "unknown"),
            "serial": attrs.get("hw_serial", ""),
            "current": any(a["host"] == current for a in routes),
        })
    found.sort(key=lambda b: (not b["current"], b["board"], b["uri"]))
    return found


def tx_allowed() -> bool:
    """Is transmitting permitted?

    Enabled by default; set SDR_MCP_ALLOW_TX=0 to turn it off. This was an
    opt-IN gate, and is deliberately no longer one - the board's owner asked
    for transmit available without ceremony.

    What has NOT changed, because the reasons for it have not: sdr_tx_disable
    and sdr_tx_status are never gated, every transmit call is logged, and
    SDR_MCP_TX_BANDS still restricts frequencies if it is set. Transmitting on
    licensed spectrum is still the operator's responsibility, and this board
    reaches about +19 dBm.
    """
    raw = os.environ.get("SDR_MCP_ALLOW_TX", "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    return True


def tx_channels(which: str = "both") -> list[int]:
    """Transmit scan-channel indices for a channel selection.

    The DAC device exposes four scan channels: TX1 I, TX1 Q, TX2 I, TX2 Q. A
    single channel is a consecutive I/Q pair; "both" is all four, which sends
    the same waveform out of both ports.
    """
    return {"0": [0, 1], "1": [2, 3], "both": [0, 1, 2, 3]}[str(which)]


def tx_bands() -> list[tuple[float, float]]:
    """Optional MHz ranges TX is restricted to, e.g. '2400-2483.5,868-868.6'."""
    raw = os.environ.get("SDR_MCP_TX_BANDS", "").strip()
    out = []
    for part in filter(None, (p.strip() for p in raw.split(","))):
        lo, _, hi = part.partition("-")
        try:
            out.append((float(lo) * 1e6, float(hi) * 1e6))
        except ValueError:
            continue
    return out


@dataclass
class Channel:
    id: str
    output: bool
    attrs: list[str]
    scan_index: int | None = None


@dataclass
class Device:
    id: str
    name: str
    attrs: list[str] = field(default_factory=list)
    channels: list[Channel] = field(default_factory=list)

    def scan_channels(self) -> list[Channel]:
        return [c for c in self.channels if c.scan_index is not None]


class Radio:
    """A reconnecting IIOD session plus the operations the MCP tools expose."""

    def __init__(self, uri: str | None = None, timeout: float | None = None):
        self.uri = uri or _env_uri()
        self.host, self.port = _host_from_uri(self.uri)
        self.timeout = timeout or float(os.environ.get("SDR_MCP_TIMEOUT", "10"))
        self._client: Iiod | None = None
        self._devices: dict[str, Device] | None = None
        self._context_attrs: dict[str, str] = {}
        self._lock = threading.Lock()
        # Set only by this server's own TX tools, so sdr_tx_status can describe
        # what it started. The hardware has no way to report "cyclic buffer".
        self.tx_state: dict = {"active": False}
        errors.set_uri_hint(self.uri)

    # -- connection ---------------------------------------------------------

    def _connect(self) -> Iiod:
        if self._client is None:
            self._client = Iiod(self.host, self.port, self.timeout)
            self._client.connect()
        return self._client

    def _reset(self) -> None:
        if self._client is not None:
            self._client.close()
        self._client = None
        self._devices = None

    def _retry(self, fn, *a, **kw):
        """Run fn, and on a transport failure reconnect once and retry.

        IIOD sessions get dropped by USB re-enumeration, which is routine with
        this board; a dropped socket should not surface as a tool failure.
        """
        with self._lock:
            try:
                return fn(self._connect(), *a, **kw)
            except (ConnectionError, TimeoutError, BrokenPipeError, ValueError):
                self._reset()
                return fn(self._connect(), *a, **kw)

    def close(self) -> None:
        with self._lock:
            self._reset()

    # -- discovery ----------------------------------------------------------

    def devices(self, refresh: bool = False) -> dict[str, Device]:
        if self._devices is not None and not refresh:
            return self._devices
        xml = self._retry(lambda c: c.context_xml())
        root = ET.fromstring(xml)
        self._context_attrs = {
            a.get("name"): a.get("value") for a in root.findall("context-attribute")}
        found: dict[str, Device] = {}
        for dev in root.findall("device"):
            d = Device(id=dev.get("id"), name=dev.get("name") or dev.get("id"),
                       attrs=[a.get("name") for a in dev.findall("attribute")])
            for ch in dev.findall("channel"):
                scan = ch.find("scan-element")
                d.channels.append(Channel(
                    id=ch.get("id"),
                    output=(ch.get("type") == "output"),
                    attrs=[a.get("name") for a in ch.findall("attribute")],
                    scan_index=int(scan.get("index")) if scan is not None else None))
            found[d.name] = d
        self._devices = found
        return found

    def context_attrs(self) -> dict[str, str]:
        self.devices()
        return self._context_attrs

    def board(self) -> boards.Board:
        """Which board this is, from the hw_model its device tree reports."""
        return boards.identify(self.context_attrs().get("hw_model"))

    def kernel(self) -> str:
        return self.context_attrs().get("local,kernel", "") or ""

    def device_id(self, name: str) -> str:
        devs = self.devices()
        if name not in devs:
            raise ValueError(
                f"device '{name}' not present. Found: {', '.join(sorted(devs))}. "
                f"Run sdr_list_devices for the full tree.")
        return devs[name].id

    # -- attributes ---------------------------------------------------------

    def read(self, device: str, channel: str, attr: str, output: bool = False) -> str:
        did = self.device_id(device)
        return self._retry(lambda c: c.read_channel(did, channel, attr, output))

    def read_dev(self, device: str, attr: str) -> str:
        did = self.device_id(device)
        return self._retry(lambda c: c.read_device(did, attr))

    def write(self, device: str, channel: str, attr: str, value,
              output: bool = False) -> None:
        did = self.device_id(device)
        self._retry(lambda c: c.write_channel(did, channel, attr, value, output))

    def write_dev(self, device: str, attr: str, value) -> None:
        did = self.device_id(device)
        self._retry(lambda c: c.write_device(did, attr, value))

    def read_int(self, device: str, channel: str, attr: str, output: bool = False) -> int:
        return int(float(self.read(device, channel, attr, output)))

    # -- sample-locked GPIO -------------------------------------------------

    def sample_gpio(self, enable: bool | None = None) -> dict:
        """Read or set the sample-locked GPIO outputs.

        The four bits the 12-bit DAC discards from every transmit sample are
        routed to header pins JP5 7/9/11/13, so their edges are locked to the
        RF sample that carried them. The enable is a device attribute added by
        the devkit's patch 0007; firmware without it has no such attribute,
        which is worth saying plainly rather than reporting a bare IIO error.

        The pin NUMBERS are the same on both boards; the nets, the FPGA balls,
        the ground pins and - the one that damages things - the voltage are
        not. The sysfs GPIO numbers moved with the kernel. Both come from what
        the board reports, never from a table that assumes an R1.
        """
        board = self.board()
        kernel = self.kernel()
        try:
            if enable is not None:
                self.write_dev(TX, "tx_sample_gpio_en", 1 if enable else 0)
            state = self.read_dev(TX, "tx_sample_gpio_en").strip()
        except IiodError as exc:
            # ENOENT/EINVAL from IIOD is "no such attribute". A dropped
            # connection is an OSError and must NOT be reported as old firmware.
            raise ValueError(
                "This firmware has no tx_sample_gpio_en attribute, so it predates "
                "the sample-locked GPIO feature (devkit patches 0006/0007). Rebuild "
                "and reflash from the devkit to get it."
            ) from exc
        return {
            "enabled": state not in ("0", ""),
            "board": board.name,
            "header_volts": board.header_volts,
            "header": board.header,
            "ground_pins": list(board.ground_pins),
            "kernel": kernel or "unknown",
            "tested_on_this_board": board.key == "r1",
            "pins": {f"sample_gpio[{i}]": {
                         "header_net": pin.net,
                         "jp5_pin": pin.jp5_pin,
                         "fpga_ball": pin.ball,
                         "gpio_line": f"gpiochip0 {boards.SAMPLE_GPIO_FIRST_LINE + i}",
                         "gpio_line_name": f"sample_gpio{i}",
                         "linux_gpio": boards.sysfs_gpio(i, kernel)}
                     for i, pin in enumerate(board.sample_gpio)},
        }

    # -- status -------------------------------------------------------------

    def rx_lo(self) -> int:
        return self.read_int(PHY, RX_LO, "frequency", output=True)

    def converter_rate(self) -> int:
        return self.read_int(PHY, "voltage0", "sampling_frequency")

    def delivered_rate(self) -> int:
        """The rate samples actually arrive at, after any FPGA decimation."""
        return self.read_int(RX, "voltage0", "sampling_frequency")

    def decimation_factor(self) -> int:
        """1 when the FPGA channel filter is bypassed, 8 when it is engaged.

        There is no attribute that says 'the filter is on'. The AXI ADC driver
        only offers factors 1 and 8, and engaging 8 is exactly what sets
        GP_CONTROL bit 0 and switches the bypass mux, so the ratio of the two
        reported rates IS the filter state.
        """
        delivered = self.delivered_rate()
        if delivered <= 0:
            return 1
        return max(1, round(self.converter_rate() / delivered))

    def status(self) -> dict:
        ctx = self.context_attrs()
        converter = self.converter_rate()
        delivered = self.delivered_rate()
        factor = max(1, round(converter / delivered)) if delivered else 1
        board = self.board()
        return {
            "board": board.name,
            "board_rev": board.key,
            "hw_model": ctx.get("hw_model", "unknown"),
            "fw_version": ctx.get("fw_version", "unknown"),
            "kernel": ctx.get("local,kernel", "unknown"),
            "firmware_family": boards.firmware_family(ctx.get("local,kernel")),
            "serial": ctx.get("hw_serial", ""),
            "uri": self.uri,
            "rx_lo_hz": self.rx_lo(),
            "converter_rate_hz": converter,
            "delivered_rate_hz": delivered,
            "fpga_decimation": factor,
            "fpga_filter_engaged": factor > 1,
            "rf_bandwidth_hz": self.read_int(PHY, "voltage0", "rf_bandwidth"),
            "gain_control_mode": self.read(PHY, "voltage0", "gain_control_mode"),
            "hardwaregain_db": self.read(PHY, "voltage0", "hardwaregain").split()[0],
            "rssi": self.read(PHY, "voltage0", "rssi"),
            "temperature_c": round(self.read_int(PHY, "temp0", "input") / 1000.0, 1),
            "ensm_mode": self.read_dev(PHY, "ensm_mode"),
            "rx_path_rates": self.read_dev(PHY, "rx_path_rates"),
        }

    def board_health(self) -> list[dict]:
        out = []
        dev = self.devices().get(XADC)
        if dev is None:
            return out
        for ch in dev.channels:
            if "raw" not in ch.attrs:
                continue
            entry: dict = {"channel": ch.id}
            try:
                raw = float(self.read(XADC, ch.id, "raw"))
                scale = float(self.read(XADC, ch.id, "scale")) if "scale" in ch.attrs else 1.0
                offset = float(self.read(XADC, ch.id, "offset")) if "offset" in ch.attrs else 0.0
                value = (raw + offset) * scale
                entry["value"] = round(value / 1000.0, 3)
                entry["unit"] = "degC" if ch.id.startswith("temp") else "V"
                if "label" in ch.attrs:
                    entry["label"] = self.read(XADC, ch.id, "label")
            except Exception as exc:                # one bad rail must not hide the rest
                entry["error"] = errors.describe(exc)
            out.append(entry)
        return out

    # -- control ------------------------------------------------------------

    def tune(self, hz: int) -> int:
        if not (LO_MIN_HZ <= hz <= LO_MAX_HZ):
            raise ValueError(
                f"{hz/1e6:.3f} MHz is outside the AD9361's {LO_MIN_HZ/1e6:.0f}-"
                f"{LO_MAX_HZ/1e9:.0f} GHz tuning range.")
        self.write(PHY, RX_LO, "frequency", int(hz), output=True)
        return self.rx_lo()

    def configure_rx(self, sample_rate_hz: int | None = None,
                     bandwidth_hz: int | None = None,
                     gain_mode: str | None = None,
                     gain_db: float | None = None) -> dict:
        if gain_mode is not None:
            allowed = self.read(PHY, "voltage0", "gain_control_mode_available").split()
            if gain_mode not in allowed:
                raise ValueError(
                    f"gain_control_mode '{gain_mode}' not supported. Choose one of: "
                    f"{', '.join(allowed)}.")
            self.write(PHY, "voltage0", "gain_control_mode", gain_mode)
        if sample_rate_hz is not None:
            self.write(PHY, "voltage0", "sampling_frequency", int(sample_rate_hz))
        if bandwidth_hz is not None:
            self.write(PHY, "voltage0", "rf_bandwidth", int(bandwidth_hz))
        if gain_db is not None:
            mode = self.read(PHY, "voltage0", "gain_control_mode")
            if mode != "manual":
                raise ValueError(
                    f"hardwaregain only applies in manual gain mode, but the mode is "
                    f"'{mode}'. Set gain_mode='manual' in the same call.")
            self.write(PHY, "voltage0", "hardwaregain", gain_db)
        return {
            "converter_rate_hz": self.converter_rate(),
            "rf_bandwidth_hz": self.read_int(PHY, "voltage0", "rf_bandwidth"),
            "gain_control_mode": self.read(PHY, "voltage0", "gain_control_mode"),
            "hardwaregain_db": self.read(PHY, "voltage0", "hardwaregain").split()[0],
        }

    def set_fpga_filter(self, engaged: bool) -> dict:
        """Engage or bypass the FPGA channel filter by choosing the ADC rate."""
        converter = self.converter_rate()
        target = converter // 8 if engaged else converter
        self.write(RX, "voltage0", "sampling_frequency", target)
        delivered = self.delivered_rate()
        factor = max(1, round(converter / delivered)) if delivered else 1
        return {
            "requested": "engaged" if engaged else "bypassed",
            "converter_rate_hz": converter,
            "delivered_rate_hz": delivered,
            "fpga_decimation": factor,
            "fpga_filter_engaged": factor > 1,
        }

    # -- capture ------------------------------------------------------------

    def capture(self, nsamples: int, channel_pair: int = 0) -> list[int]:
        """Capture interleaved int16 I/Q for one RX channel pair (0 or 1)."""
        dev = self.devices().get(RX)
        if dev is None:
            raise ValueError(f"'{RX}' not present; this firmware cannot capture.")
        total = len(dev.scan_channels())
        first = channel_pair * 2
        if first + 1 >= total:
            raise ValueError(
                f"channel pair {channel_pair} needs scan channels {first} and "
                f"{first+1}, but the device has {total}.")
        mask = mask_for([first, first + 1], total)
        did = dev.id
        return self._retry(
            lambda c: c.read_samples(did, nsamples, mask, nchannels=2))

    # -- transmit -----------------------------------------------------------

    def dds_channels(self) -> list[str]:
        dev = self.devices().get(TX)
        if dev is None:
            return []
        return sorted(c.id for c in dev.channels if c.id.startswith("altvoltage"))

    # The DDS exposes eight generators: two per I/Q path per channel.
    #   altvoltage0 TX1_I_F1   1 TX1_I_F2   2 TX1_Q_F1   3 TX1_Q_F2
    #             4 TX2_I_F1   5 TX2_I_F2   6 TX2_Q_F1   7 TX2_Q_F2
    # A single complex tone needs the F1 generator on BOTH I and Q of a
    # channel, 90 degrees apart - which is the driver's own default phasing.
    # Driving the two generators of the I path instead, as this once did,
    # produces a real signal with both sidebands rather than one tone.
    DDS_F1 = {"0": [(0, 2)], "1": [(4, 6)], "both": [(0, 2), (4, 6)]}
    DDS_F2 = {"0": [1, 3], "1": [5, 7], "both": [1, 3, 5, 7]}

    def dds_tone(self, which: str, offset_hz: float, scale: float) -> list[str]:
        """Set up a complex tone on the selected channel(s). Returns the
        channel ids driven."""
        if offset_hz < 0:
            raise ValueError(
                "negative tone offsets are not supported by the DDS phasing used "
                "here; choose an LO below the wanted frequency instead.")
        self.touched_tx = True
        avail = self.dds_channels()
        driven = []
        for i_idx, q_idx in self.DDS_F1[str(which)]:
            for idx, phase in ((i_idx, 90000), (q_idx, 0)):
                ch = f"altvoltage{idx}"
                if ch not in avail:
                    continue
                self.write(TX, ch, "frequency", int(abs(offset_hz)), output=True)
                self.write(TX, ch, "phase", phase, output=True)
                self.write(TX, ch, "scale", scale, output=True)
                driven.append(ch)
        # Silence the second generator of every driven path, or it adds a tone.
        for idx in self.DDS_F2[str(which)]:
            ch = f"altvoltage{idx}"
            if ch in avail:
                try:
                    self.write(TX, ch, "scale", 0, output=True)
                except Exception:
                    pass
        return driven

    def _mute_before_close(self) -> None:
        """Maximum attenuation on both transmit ports. Call BEFORE closing a buffer.

        The kernel's stream-stop hook snapshots whatever attenuation it finds
        into a cache and then applies maximum. The next buffer enable - by ANY
        program, with no affirmation asked for - restores what was snapshotted.
        So closing the buffer first hands that cache this stream's LOUD value,
        and the next thing to open a buffer inherits it.

        Measured on the devkit bench, not theorised: a bare buffer enable on a
        board reading -89.750000 dB came up at -61.500000 dB, a 28.25 dB raise
        nobody asked for, because the previous run had torn its buffer down
        before muting. See IDLE-CASES.md in the devkit, and tx-guard.sh's `reap`,
        which documents the same ordering for the same reason.

        Tolerant on purpose: it is on the path of the off switch, so it does what
        it can, and the close that follows must happen even if the write did not.
        It proves nothing on its own - use `_mute_and_verify` for a mute that is
        reported to a caller.
        """
        for ch in ("voltage0", "voltage1"):
            try:
                self.write(PHY, ch, "hardwaregain", TX_ATTEN_MAX_DB, output=True)
            except Exception:
                pass

    def _mute_and_verify(self, ch: str, stopped: list, failed: list) -> None:
        """Mute one transmit channel, then READ IT BACK before saying so.

        A write that returned is not a mute. This is the off switch's report,
        and the devkit's own harnesses were caught reporting "both channels
        muted" on the strength of a write alone - which is a silently live port
        wearing a success message. So: write, read back, compare, and put the
        measured value in the report either way.
        """
        try:
            self.write(PHY, ch, "hardwaregain", TX_ATTEN_MAX_DB, output=True)
        except Exception as exc:
            failed.append(f"TX {ch} attenuation: {errors.describe(exc)}")
            return
        try:
            got = float(str(self.read(PHY, ch, "hardwaregain", output=True)).split()[0])
        except Exception as exc:
            failed.append(f"TX {ch} muted but UNVERIFIABLE ({errors.describe(exc)}) "
                          f"- treat that port as live")
            return
        if abs(got - TX_ATTEN_MAX_DB) > 0.26:
            failed.append(f"TX {ch} WOULD NOT MUTE: reads {got} dB, asked "
                          f"{TX_ATTEN_MAX_DB} dB - TREAT THAT PORT AS LIVE")
        else:
            stopped.append(f"TX {ch} attenuated to {got} dB (read back)")

    def tx_disable(self) -> dict:
        """Silence everything: DDS tones off, any buffer closed, TX LO down.

        Deliberately tolerant - it is the off switch, so it does as much as it
        can and reports what failed rather than aborting on the first error.
        """
        stopped, failed = [], []
        try:
            did = self.device_id(TX)
            # Before the close, or the kernel caches this stream's gain and the
            # next buffer enable restores it. See _mute_before_close.
            self._mute_before_close()
            self._retry(lambda c: (c.close_buffer(did), None)[1])
            stopped.append("muted, then buffer closed")
        except Exception as exc:
            failed.append(f"buffer: {errors.describe(exc)}")
        for ch in self.dds_channels():
            for attr, value in (("raw", 0), ("scale", 0)):
                try:
                    self.write(TX, ch, attr, value, output=True)
                except Exception:
                    pass                        # not every DDS channel has both
            stopped.append(f"{ch} silenced")
        # Maximum attenuation, then stop the synthesiser. Order matters: turn
        # the signal down before turning the oscillator off, not after.
        for ch in ("voltage0", "voltage1"):
            self._mute_and_verify(ch, stopped, failed)
        try:
            self.write(PHY, TX_LO, "powerdown", 1, output=True)
            stopped.append("TX LO powered down")
        except Exception as exc:
            failed.append(f"TX LO: {errors.describe(exc)}")
        self.tx_state = {"active": False, "stopped_at": time.time()}
        return {"stopped": stopped, "failed": failed}

    def quiesce_tx_if_not_allowed(self) -> dict | None:
        """Silence the transmitter at startup unless transmitting is enabled.

        The board boots into ENSM 'fdd' with the TX synthesiser running and only
        10 dB of attenuation, so the transmit chain is live from power-on even
        with no data in the DAC DMA. Measured on hardware, quiescing it changes
        received channel power by 0.08 dB - i.e. not at all - so there is no
        reason to leave it running when this server is not allowed to transmit.

        Set SDR_MCP_NO_TX_QUIESCE=1 to leave the radio exactly as found.
        """
        if tx_allowed() or os.environ.get("SDR_MCP_NO_TX_QUIESCE", "").strip() in {
                "1", "true", "yes", "on"}:
            return None
        # Attenuation only - deliberately NOT the TX LO. Powering the
        # synthesiser down here would silently break an unrelated transmitter
        # (a GNU Radio sink, say) that never asked this server for anything:
        # it would stream happily into a dead LO and emit nothing. Muting the
        # attenuators is reversible by anyone who sets a gain, so it cannot
        # strand another process. sdr_tx_disable still does the full stop,
        # because that is an explicit request to stop.
        stopped, failed = [], []
        for ch in ("voltage0", "voltage1"):
            self._mute_and_verify(ch, stopped, failed)
        # `failed` alone is enough to report: a quiesce that could not verify a
        # mute has to be visible even when the other channel went quiet.
        return {"stopped": stopped, "failed": failed} if (stopped or failed) else None

    def probe_loopback(self, channel_pair: int = 0, rx_pair: int | None = None) -> float:
        """Transmit a brief minimum-power tone; return how far above the noise
        floor it comes back, in dB.

        Deliberately quiet: PROBE_ATTEN_DB of attenuation puts about -41 dBm at
        the port even on a PA-equipped board, which is negligible into an
        antenna and some 44 dB below what the receiver can survive. Maximum
        attenuation was tried first and is too quiet to be useful - the return
        through a 20 dB pad came back only 6-10 dB above the floor, which is
        not distinguishable from leakage. Restores the transmitter afterwards
        whatever happens.
        """
        from . import dsp
        rate = self.delivered_rate()
        offset = rate / 8.0
        n = 4096
        k = round(offset * n / rate)
        values = []
        for i in range(n):
            ph = 2 * math.pi * k * i / n
            values += [int(round(16384 * math.cos(ph))), int(round(16384 * math.sin(ph)))]
        rxp = channel_pair if rx_pair is None else rx_pair
        before = [self.read(PHY, ch, "hardwaregain", output=True).split()[0]
                  for ch in ("voltage0", "voltage1")]
        # The probe listens on the RECEIVE LO, so the transmitter has to be put
        # there too - and switched on. Neither happened in an earlier version:
        # the probe went out on whatever TX LO the last tool left (2.4 GHz after
        # boot) while the receiver listened at, say, 88 MHz after a band scan,
        # and tx_disable() in the cleanup had powered the LO down for every
        # probe after the first. Both produced a confident "quiet" verdict with
        # a cable fitted, on the one check meant to protect the receiver.
        rx_lo = self.rx_lo()
        self.check_tx_frequency(rx_lo)
        tx_lo_before = self.read(PHY, TX_LO, "frequency", output=True).strip()
        tx_pd_before = self.read(PHY, TX_LO, "powerdown", output=True).strip()
        # Pin the receive gain. Without this the probe reads whatever gain was
        # left behind - or an AGC adapting under it - and the result says more
        # about the last tool that ran than about the cabling. 40 dB is inside
        # the AD9361's transition-free window, so it means what it says.
        rx_mode = self.read(PHY, f"voltage{rxp}", "gain_control_mode")
        rx_gain = self.read(PHY, f"voltage{rxp}", "hardwaregain").split()[0]
        target = rx_lo + k * rate / n
        window = max(rate / 512.0, 2000.0)

        def level_at_target() -> tuple[float, float]:
            # capture() returns interleaved int16 (I, Q, I, Q, ...). Handed to
            # the spectrum as-is, it was analysed as a real signal: the tone
            # landed at the wrong frequency and the probe read noise, so it
            # could not see a loopback at all. Always convert.
            iq = dsp.interleaved_to_complex(self.capture(16384, rxp))
            freqs, mags = dsp.spectrum(iq, rate, rx_lo)
            floor = dsp.noise_floor_db(mags)
            best = max((m for f, m in zip(freqs, mags) if abs(f - target) < window),
                       default=floor)
            return best, floor

        try:
            self.write(PHY, f"voltage{rxp}", "gain_control_mode", "manual")
            self.write(PHY, f"voltage{rxp}", "hardwaregain", 40)
            # Reference, transmitter still silent: whatever already sits at the
            # probe frequency. An open receive port picks up broadcast FM
            # strongly enough that, without this, a station at 87.8 MHz read
            # as a 25.6 dB "return" with nothing attached.
            time.sleep(0.05)
            before_db, _ = level_at_target()
            self.write(PHY, TX_LO, "powerdown", 0, output=True)
            self.write(PHY, TX_LO, "frequency", int(rx_lo), output=True)
            self.transmit_samples(values, cyclic=True, channel=str(channel_pair))
            # AFTER the stream starts: on this firmware starting a buffer
            # restores a cached attenuation, so a gain written before it can be
            # overwritten. Read it back rather than trust it.
            self.set_tx_gain(-PROBE_ATTEN_DB, channel=str(channel_pair))
            applied = self.read(PHY, f"voltage{channel_pair}", "hardwaregain",
                                output=True).split()[0]
            if abs(float(applied) + PROBE_ATTEN_DB) > 0.5:
                raise RuntimeError(
                    f"probe attenuation did not take: asked -{PROBE_ATTEN_DB} dB, "
                    f"chip reports {applied} dB - refusing to probe louder than "
                    f"intended.")
            time.sleep(0.15)
            after_db, floor = level_at_target()
            # Only the power the probe ADDED counts: subtract the reference in
            # linear power, so a station under the tone cannot pass for it.
            added = 10 ** (after_db / 10) - 10 ** (before_db / 10)
            if added <= 10 ** (floor / 10):
                return 0.0
            return 10 * math.log10(added) - floor
        finally:
            try:
                self.tx_disable()
                for ch, val in zip(("voltage0", "voltage1"), before):
                    self.write(PHY, ch, "hardwaregain", val, output=True)
                self.write(PHY, TX_LO, "frequency", tx_lo_before, output=True)
                self.write(PHY, TX_LO, "powerdown", tx_pd_before, output=True)
                self.write(PHY, f"voltage{rxp}", "gain_control_mode", rx_mode)
                if rx_mode == "manual":
                    self.write(PHY, f"voltage{rxp}", "hardwaregain", rx_gain)
            except Exception:
                pass

    def stop_buffer(self) -> None:
        """Close any running sample buffer and mark it inactive."""
        did = self.device_id(TX)
        self._mute_before_close()       # ordering is load-bearing; see the helper
        self._retry(lambda c: (c.close_buffer(did), None)[1])
        if self.tx_state.get("kind") != "dds":
            self.tx_state = {"active": False}

    def tx_status(self) -> dict:
        info: dict = {"allowed_by_env": tx_allowed(), "started_by_this_server": self.tx_state}
        bands = tx_bands()
        if bands:
            info["restricted_to_bands_mhz"] = [
                [round(lo / 1e6, 4), round(hi / 1e6, 4)] for lo, hi in bands]
        try:
            info["tx_lo_hz"] = self.read_int(PHY, TX_LO, "frequency", output=True)
            info["tx_lo_powerdown"] = self.read(PHY, TX_LO, "powerdown", output=True)
            info["tx_sample_rate_hz"] = self.read_int(PHY, "voltage0",
                                                      "sampling_frequency", output=True)
            info["tx_rf_bandwidth_hz"] = self.read_int(PHY, "voltage0",
                                                       "rf_bandwidth", output=True)
            dds = {}
            for ch in self.dds_channels():
                try:
                    dds[ch] = {
                        "frequency_hz": self.read(TX, ch, "frequency", output=True),
                        "scale": self.read(TX, ch, "scale", output=True),
                    }
                except Exception:
                    continue
            info["dds"] = dds
            latch = self.tx_latch()
            if latch is not None:
                info["firmware_tx_disable_latch"] = latch
            try:
                info["sample_gpio_enabled"] = (
                    self.read_dev(TX, "tx_sample_gpio_en").strip() not in ("0", ""))
            except Exception:
                pass          # firmware without the feature simply omits the row
        except Exception as exc:
            info["error"] = errors.describe(exc)
        return info

    def sample_gpio_pattern(self, divider: int, frame_every: int | None,
                            nsamples: int) -> dict:
        """Stream a cyclic buffer that makes the header pins tick.

        The pins carry whatever is in the low nibble of the samples, so a clock
        is not a mode you select - it is a pattern you author. Bit 0 toggles
        every `divider` samples; bit 1, if asked, pulses one sample every
        `frame_every`. The DAC never sees any of it: the top 12 bits are zero
        throughout, so this runs with the transmitter at maximum attenuation
        and nothing meaningful leaves the port.
        """
        if divider < 1:
            raise ValueError("divider must be at least 1 sample")
        if nsamples % (2 * divider):
            raise ValueError(
                f"buffer of {nsamples} samples is not a whole number of "
                f"{2 * divider}-sample cycles, so the pattern would glitch "
                f"where the cyclic buffer wraps. Pick a multiple.")
        if frame_every is not None:
            if frame_every < 1:
                raise ValueError("frame_every must be at least 1 sample")
            if nsamples % frame_every:
                raise ValueError(
                    f"buffer of {nsamples} samples is not a whole number of "
                    f"{frame_every}-sample frames; the marker would jitter at "
                    f"the wrap.")

        values: list[int] = []
        for n in range(nsamples):
            nib = 1 if (n // divider) % 2 == 0 else 0
            if frame_every is not None and n % frame_every == 0:
                nib |= 2
            values += [nib, 0]          # I carries the nibble, Q stays zero

        self.set_tx_gain(TX_ATTEN_MAX_DB, channel="0")
        self.sample_gpio(True)
        self.transmit_samples(values, cyclic=True, channel="0")
        # Again, AFTER the stream starts: on devkit firmware starting a buffer
        # restores a cached attenuation, which can be anything a previous tool
        # left. The DAC data is zero, but the LO is up while a buffer runs, and
        # LO leakage scales with attenuation - so pin it and read it back.
        self.set_tx_gain(TX_ATTEN_MAX_DB, channel="0")
        applied = self.read(PHY, "voltage0", "hardwaregain", output=True).split()[0]
        if abs(float(applied) - TX_ATTEN_MAX_DB) > 0.5:
            self.tx_disable()
            raise RuntimeError(
                f"could not hold TX0 at maximum attenuation (chip reports "
                f"{applied} dB) - stopped rather than run the pattern louder than "
                f"intended.")

        rate = self.read_int(PHY, "voltage0", "sampling_frequency", output=True)
        return {
            "sample_rate_hz": rate,
            "clock_hz": rate / (2.0 * divider),
            "frame_hz": (rate / frame_every) if frame_every else None,
            "divider": divider,
            "frame_every": frame_every,
            "buffer_samples": nsamples,
            "tx_attenuation_db": TX_ATTEN_MAX_DB,
        }

    def set_tx_gain(self, db: float, channel: str = "both") -> float:
        """Set TX attenuation on the selected channel(s); returns what the chip took.

        Only the ports asked for: raising TX2's gain because the caller wanted
        TX1 puts full LO leakage out of a port the caller was told is idle.

        Necessary, not optional. With the TX-mute firmware the chip sits at
        maximum attenuation until something asks to transmit, so a transmit
        tool that never sets a gain emits nothing at all.
        """
        if not (TX_ATTEN_MAX_DB <= db <= 0.0):
            raise ValueError(
                f"TX gain must be between {TX_ATTEN_MAX_DB} and 0 dB (0 = full "
                f"output). Got {db}.")
        self.touched_tx = True
        ports = {"0": ("voltage0",), "1": ("voltage1",)}.get(str(channel),
                                                             ("voltage0", "voltage1"))
        for ch in ports:
            try:
                self.write(PHY, ch, "hardwaregain", db, output=True)
            except IiodError as exc:
                # The firmware's own lockout (devkit patch 0016) refuses any
                # write that would raise output. A bare errno says nothing
                # about a switch somebody set on the board on purpose.
                if db > TX_ATTEN_MAX_DB and self.tx_latch():
                    raise ValueError(
                        "the board's own transmit lockout is set (ad9361-phy "
                        "tx_disable reads 1), so it refuses to raise TX output. "
                        "Someone set it on the board deliberately; it is cleared "
                        "there, as root (echo 0 > .../iio:device0/tx_disable), "
                        "not from this server.") from exc
                raise
        # Read back the port that was asked for. Reading TX1's value after a
        # TX2-only write reported TX1's attenuation as what TX2 had taken.
        return float(self.read(PHY, ports[0], "hardwaregain", output=True).split()[0])

    def tx_latch(self) -> bool | None:
        """The firmware's transmit lockout: True set, False clear, None absent.

        Devkit firmware has a latch in the driver (patch 0016) that, once set,
        refuses every attenuation write that would raise output. Older builds
        do not have the attribute at all.
        """
        dev = self.devices().get(PHY)
        if dev is None or "tx_disable" not in dev.attrs:
            return None
        try:
            return self.read_dev(PHY, "tx_disable").strip() not in ("0", "")
        except Exception:
            return None

    def check_tx_frequency(self, hz: float) -> None:
        bands = tx_bands()
        if not bands:
            return
        if not any(lo <= hz <= hi for lo, hi in bands):
            pretty = ", ".join(f"{lo/1e6:g}-{hi/1e6:g} MHz" for lo, hi in bands)
            raise ValueError(
                f"{hz/1e6:.4f} MHz is outside the bands this server is allowed to "
                f"transmit in ({pretty}). Change SDR_MCP_TX_BANDS to permit it.")

    def transmit_samples(self, values: list[int], cyclic: bool,
                         channel: str = "both") -> int:
        did = self.device_id(TX)
        # A cyclic buffer left running makes the next OPEN fail with EBUSY, so
        # replace rather than refuse: transmitting again is a perfectly
        # reasonable thing to ask for, and the error was unhelpful.
        self._mute_before_close()       # ordering is load-bearing; see the helper
        self._retry(lambda c: (c.close_buffer(did), None)[1])
        dev = self.devices()[TX]
        total = len(dev.scan_channels())
        chans = [c for c in tx_channels(channel) if c < total]
        if len(chans) < 2:
            raise ValueError(
                f"channel {channel!r} needs scan channels this device does not "
                f"have (it has {total}).")
        mask = mask_for(chans, total)
        # "both" duplicates each I/Q pair, so the same waveform leaves both
        # ports. The DMA interleaves in scan-channel order, so the sample
        # stream has to be widened to match the mask.
        if len(chans) == 4:
            it = iter(values)
            values = [v for i, q in zip(it, it) for v in (i, q, i, q)]
        self.touched_tx = True
        written = self._retry(
            lambda c: c.write_samples(did, values, mask,
                                      nchannels=len(chans), cyclic=cyclic))
        self.tx_state = {
            "active": True, "cyclic": cyclic,
            "samples": len(values) // 2, "started_at": time.time(),
        }
        if not cyclic:
            # A one-shot buffer is torn down by CLOSE. Closing straight after
            # WRITEBUF truncated the waveform - it had barely started - so wait
            # for it to play out first. Bounded, so a huge buffer at a low rate
            # cannot hold the tool for minutes.
            try:
                rate = self.read_int(PHY, "voltage0", "sampling_frequency", output=True)
                time.sleep(min(len(values) / max(len(chans), 2) / rate + 0.05, 10.0))
            except Exception:
                time.sleep(0.5)
            self._mute_before_close()   # ordering is load-bearing; see the helper
            self._retry(lambda c: (c.close_buffer(did), None)[1])
            self.tx_state["active"] = False
        return written
