"""The radio settings of a Mobility Express's access point: what the controller asks for, what a radio runs, and the commands
between the two (docs/mobilityexpress.md, "Changing the radios"). No connection is made here.
"""

import re
from typing import NamedTuple

AUTO = "auto"
WIDTHS = (20, 40, 80)
BELOW_MAX = {"high": 0, "medium": 6, "low": 12}     # dB below the radio's highest level: this agent's reading of UniFi's words
# Of the controller's config, what a restarted agent needs to compare the radios again. No secret among them.
KEPT = re.compile(r"radio\.\d+\.(?:phyname|status|channel|ieee_mode|txpower|txpower_mode)")


class Want(NamedTuple):
    channel: object        # a number, or AUTO
    width: int
    power: object          # dBm, a word of BELOW_MAX, or AUTO
    on: bool = True


class Live(NamedTuple):
    on: bool               # as it is set, not whether it is up
    channel: int
    fixed: bool            # the channel is set by hand, not by the Mobility Express
    width: int
    level: int
    level_fixed: bool
    levels: dict           # {level: dBm}; they depend on the channel
    allowed: frozenset     # channels


def wants(system_cfg):
    """({slot: Want}, [what is not understood]) of a controller's config."""
    kv = dict(line.split("=", 1) for line in system_cfg.split("\n")          # not splitlines(), as in accesspoint.py
              if KEPT.fullmatch(line.partition("=")[0]) and "=" in line)
    out, odd = {}, []
    for key, name in kv.items():
        m = re.fullmatch(r"(radio\.\d+)\.phyname", key)
        slot = re.fullmatch(r"wifi(\d)", name)
        if not m or not slot:
            continue
        channel, mode, power, width = (kv.get(f"{m[1]}.{k}", "") for k in ("channel", "txpower_mode", "txpower", "ieee_mode"))
        width = re.search(r"ht(\d+)", width)
        value = int(power) if mode == "custom" and power.isdigit() else mode
        if not (channel == AUTO or channel.isdigit()) or not width or not (isinstance(value, int) or value in (AUTO, "disabled", *BELOW_MAX)):
            odd.append(f"{name}: channel {channel!r}, power {mode!r} {power!r}, mode {kv.get(m[1] + '.ieee_mode')!r}")
            continue
        out[int(slot[1])] = Want(channel if channel == AUTO else int(channel), int(width[1]), value,
                                 kv.get(f"{m[1]}.status") != "disabled" and value != "disabled")
    return out, odd


def live(text):
    """What a radio runs, from its `show ap config`. Raises ValueError when something is missing."""
    text = text[max(text.find("Attributes for Slot"), 0):]

    def get(pattern, part=text):
        m = re.search(pattern, part, re.M)
        if not m:
            raise ValueError(f"no {pattern.split('[')[0].strip('^ *').strip()!r} in the radio's settings")
        return m[1]
    dots = r"[ .]*\. *"
    phy = get(r"^ *(Phy (?:OFDM|DSSS)[\s\S]*)")
    allowed = get(r"Allowed Channel List" + dots + r"((?:[\d,]+\s*(?:\.+ *)?)+)", phy)
    return Live(get(r"^ *Administrative State" + dots + r"(\w+)") == "ADMIN_ENABLED",
                int(get(r"^ *Current Channel" + dots + r"\(?(\d+)", phy)),
                get(r"^ *Configuration" + dots + r"(\w+)", phy) != "AUTOMATIC",
                int(get(r"^ *Channel Width" + dots + r"(\d+)", phy)),
                int(get(r"^ *Current Tx Power Level" + dots + r"(\d+)")),
                get(r"^ *Tx Power Configuration" + dots + r"(\w+)") != "AUTOMATIC",
                {int(n): int(dbm) for n, dbm in re.findall(r"^ *Tx Power Level (\d)" + dots + r"(-?\d+) dBm", text, re.M)},
                frozenset(map(int, re.findall(r"\d+", allowed))))


def level(want, now):
    """The level for a power: the strongest that is not above it, or the weakest there is."""
    top = max(now.levels.values())
    dbm = top - BELOW_MAX[want.power] if want.power in BELOW_MAX else want.power
    under = [n for n, v in now.levels.items() if v <= dbm]
    return min(under) if under else max(now.levels)


def refused(slot, want, now):
    """Why a radio is not changed, or None."""
    if not want.on:
        return "turning a radio off is not done from here"
    if not now.on:
        return "the radio is turned off on the Mobility Express, and is left so"
    if want.channel != AUTO and want.channel not in now.allowed:
        return f"channel {want.channel} is not one the access point may use ({', '.join(map(str, sorted(now.allowed)))})"
    if slot and want.channel != AUTO and want.width not in WIDTHS:
        return f"{want.width} MHz is not one of {', '.join(map(str, WIDTHS))}"
    if want.power != AUTO and not now.levels:
        return "the access point names no power levels"
    return None


def differs(slot, want, now):
    """({"channel", "power"} to change, in words). The width counts with a fixed channel only: with an automatic one the Mobility
    Express chooses both, and takes no width. 2.4 GHz stays at 20 MHz."""
    out = {}
    if want.channel == AUTO:
        if now.fixed:
            out["channel"] = f"channel {now.channel} -> auto"
    else:
        width = want.width if slot else now.width
        if not now.fixed or (now.channel, now.width) != (want.channel, width):
            was = f"{now.channel}{'' if now.fixed else ' (auto)'}"
            out["channel"] = f"channel {was} at {now.width} MHz -> {want.channel} at {width} MHz"
    if want.power == AUTO:
        if now.level_fixed:
            out["power"] = f"power {now.levels.get(now.level)} dBm -> auto"
    elif now.levels and (not now.level_fixed or now.level != level(want, now)):
        was = f"{now.levels.get(now.level)} dBm{'' if now.level_fixed else ' (auto)'}"
        out["power"] = f"power {was} -> {now.levels[level(want, now)]} dBm"
    return out


def commands(band, ap, slot, want, now):
    """What changes a radio, which has to be off meanwhile. Every one names the access point."""
    todo, out = differs(slot, want, now), []
    if "channel" in todo:
        if want.channel == AUTO:
            # The width first: a radio handed back without it was left at 20 MHz until the next automatic assignment.
            out += [f"config {band} chan_width {ap} {now.width}"] * bool(slot) + [f"config {band} channel ap {ap} global"]
        else:
            out += [f"config {band} channel ap {ap} {want.channel}"]
            out += [f"config {band} chan_width {ap} {want.width}"] * bool(slot)     # taken with a fixed channel only
    if "power" in todo:
        out.append(f"config {band} txPower ap {ap} {'global' if want.power == AUTO else level(want, now)}")
    return out


def back(band, ap, slot, old):
    """What gives a radio its old settings again."""
    out = [f"config {band} channel ap {ap} {old.channel}"] + [f"config {band} chan_width {ap} {old.width}"] * bool(slot)
    out += [f"config {band} channel ap {ap} global"] * (not old.fixed)
    return out + [f"config {band} txPower ap {ap} {old.level if old.level_fixed else 'global'}"]
