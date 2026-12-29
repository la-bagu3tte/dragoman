"""Changing the radios of a Mobility Express's access point (agent/mobilityexpress_radio.py, docs/mobilityexpress.md). The stand-in
answers as the real one did: it takes a setting only while the radio is off, and a width only with a fixed channel."""
import contextlib
import os
import re
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import clishell
import lifecycle
import mobilityexpress as me
import mobilityexpress_radio as radios
from tests.test_mobilityexpress import Controller, text

AP = "AP-South"
SLOTS = {"802.11b": 0, "802.11a": 1}


def cfg(ng=("auto", "auto"), na=("auto", "auto"), width=40, off=()):
    """A controller's config: (channel, power) by radio."""
    out = ["aaa.1.id=6b0000000000000000000001", "aaa.1.ssid=Lab", "aaa.1.wpa.psk=wifi-password"]
    for n, (channel, power), mode in ((1, ng, "11nght20"), (2, na, f"11naht{width}")):
        dbm = isinstance(power, int)
        out += [f"radio.{n}.phyname=wifi{n - 1}", f"radio.{n}.channel={channel}", f"radio.{n}.ieee_mode={mode}",
                f"radio.{n}.txpower_mode={'custom' if dbm else power}", f"radio.{n}.txpower={power if dbm else 'auto'}",
                f"radio.{n}.status={'disabled' if n - 1 in off else 'enabled'}"]
    return "\n".join(out) + "\n"


class Radios(Controller):
    """A Mobility Express whose radios can be set."""

    def __init__(self):
        super().__init__()
        self.reset()

    def reset(self):
        self.typed.clear()
        self.now = {band: {"on": True, "channel": ch, "fixed": False, "width": w, "level": 1, "level_fixed": False}
                    for band, ch, w in (("802.11b", 6, 20), ("802.11a", 100, 80))}
        self.deaf, self.cut, self.down = False, None, set()

    def _answer(self, cmd):
        if self.cut and re.search(self.cut, cmd):
            self.cut = None
            raise OSError("cut")                 # the session ends without an answer
        if (m := re.fullmatch(r"show ap config (802\.11[ab]) AP-South", cmd)):
            return self.show(m[1])
        m = re.fullmatch(r"config (802\.11[ab]) (disable|enable|channel ap|txPower ap|chan_width) AP-South ?(\w*)", cmd)
        if not m:
            return "" if cmd.startswith("config ap led-state flash ") else super()._answer(cmd)
        r, what, value = self.now[m[1]], m[2], m[3]
        if what in ("disable", "enable"):
            r["on"] = what == "enable"
        elif r["on"] or what == "chan_width" and not r["fixed"]:
            return f"Radio [Slot {SLOTS[m[1]]}] is not Disabled or Customize is not enabled\n"
        elif self.deaf:
            pass
        elif what == "chan_width":
            if r["width"] == int(value):
                return f"[Slot {SLOTS[m[1]]}] Channel Width already configured\n"
            r["width"] = int(value)
        elif what == "channel ap":
            r["fixed"] = value != "global"
            if not r["fixed"]:
                return "[Slot 1] Note: Channel selection  maybe sub-optimal. Corrections will be made  the next time DCA runs.\n"
            r["channel"] = int(value)
            if r["level_fixed"]:
                return "Note: Due to regulatory constraints, absolute power (in dBm) will vary among different channels.\n"
        elif value == "global" and not r["level_fixed"]:
            return f"This AP [slot {SLOTS[m[1]]}] already in requested config.\n"
        else:
            r["level_fixed"] = value != "global"
            r["level"] = int(value) if r["level_fixed"] else 1
        return ""

    def show(self, band):
        r, out = self.now[band], text(f"show ap config {band} AP-South")
        head, _, tail = out.partition("Attributes for Slot")
        for label, value in (("Administrative State", "ADMIN_ENABLED" if r["on"] else "ADMIN_DISABLED"),
                             ("Operation State", "UP" if r["on"] and band not in self.down else "DOWN"),
                             ("Current Channel", r["channel"]), ("Channel Width", f"{r['width']}MHz"),
                             ("Current Tx Power Level", r["level"]),
                             ("Tx Power Configuration", "CUSTOMIZED" if r["level_fixed"] else "AUTOMATIC")):
            tail, n = re.subn(rf"^( *{label}[ .]*\. *)\S+", rf"\g<1>{value}", tail, count=1, flags=re.M)
            assert n == 1, label
        tail = re.sub(r"(Phy (?:OFDM|DSSS).*\n *Configuration \.+ )\w+", rf"\g<1>{'CUSTOMIZED' if r['fixed'] else 'AUTOMATIC'}", tail)
        return head + "Attributes for Slot" + tail

    def changes(self):
        return [c for c in self.typed if not c.startswith("show ") and c != "config paging disable"]


class Reading(unittest.TestCase):
    def test_what_the_radios_run(self):
        self.assertEqual(radios.live(text("show ap config 802.11a AP-South"))[:6], (True, 100, False, 80, 1, False))
        ng = radios.live(text("show ap config 802.11-abgn AP-North"))
        self.assertEqual((ng.channel, ng.fixed, ng.width, ng.level_fixed, ng.levels), (11, False, 20, False, {1: 14, 2: 11, 3: 8, 4: 5, 5: 2}))
        self.assertIn(13, ng.allowed)
        na = radios.live(text("show ap config 802.11a AP-South"))
        self.assertTrue({36, 64, 100, 140} <= na.allowed)                    # the list goes on over a second line
        self.assertNotIn(120, na.allowed)

    def test_what_the_controller_asks_for(self):
        got, odd = radios.wants(cfg(ng=(6, "low"), na=(100, 14), width=80))
        self.assertEqual((got, odd), ({0: radios.Want(6, 20, "low"), 1: radios.Want(100, 80, 14)}, []))
        self.assertFalse(radios.wants(cfg(off=(0,)))[0][0].on)
        self.assertEqual(radios.wants(""), ({}, []))

    def test_what_is_not_understood_is_named_and_left(self):
        got, odd = radios.wants(cfg(ng=(6, "turbo")))
        self.assertEqual((list(got), len(odd)), ([1], 1))

    def test_power_never_above_what_was_asked(self):
        now = radios.live(text("show ap config 802.11a AP-South"))           # 17, 14, 11, 8, 5, 2 dBm
        for power, level in ((30, 1), (17, 1), (16, 2), (14, 2), (2, 6), (1, 6), ("high", 1), ("medium", 3), ("low", 5)):
            self.assertEqual(radios.level(radios.Want("auto", 80, power), now), level, power)

    def test_the_controllers_width_waits_for_a_fixed_channel(self):
        now = radios.live(text("show ap config 802.11a AP-South"))
        self.assertEqual(radios.differs(1, radios.Want("auto", 40, "auto"), now), {})
        self.assertIn("40 MHz", radios.differs(1, radios.Want(100, 40, "auto"), now)["channel"])


class Commands(unittest.TestCase):
    def test_only_this_access_point(self):
        allowed = me.writer("AP-South").allowed
        ok = ["config 802.11a disable AP-South", "config 802.11-abgn enable AP-South", "config 802.11b channel ap AP-South global",
              "config 802.11a chan_width AP-South 80", "config 802.11a txPower ap AP-South 2", "config ap led-state flash disable AP-South",
              "show client summary"]
        no = ["config 802.11a disable network", "config 802.11a disable AP-North", "config 802.11a disable AP-South2", "save config",
              "config 802.11a channel global auto", "config ap led-state disable all", "config ap reset AP-South", "config wlan disable 1",
              "config 802.11a disable AP-South\nsave config", "config 802.11a txPower ap AP-South 9", "config 802.11a disable"]
        self.assertEqual([c for c in ok if not allowed.fullmatch(c)], [])
        self.assertEqual([c for c in no if allowed.fullmatch(c)], [])
        self.assertFalse(me.writer("AP.South").allowed.fullmatch("config 802.11a disable AP-South"))


class Writing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wlc = Radios()
        cls.addClassCleanup(cls.wlc.close)

    def setUp(self):
        self.wlc.reset()
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = state.name
        for name, value in (("SETTLE", 0), ("LOOKS", 2)):
            p = mock.patch.object(me, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.sleeps = mock.patch.object(me.asyncio, "sleep", mock.AsyncMock())

    def backend(self, apply="1", **more):
        env = {"MOBILITYEXPRESS_HOST": "127.0.0.1", "MOBILITYEXPRESS_PORT": str(self.wlc.port), "MOBILITYEXPRESS_USER": "reader",
               "MOBILITYEXPRESS_PW": "secret", "MOBILITYEXPRESS_AP": AP, "MOBILITYEXPRESS_APPLY": apply, **more}
        with mock.patch.dict(os.environ, env):
            b = me.MobilityExpressBackend(self.state)
        self.read(b)
        return b

    def read(self, b):
        b._read_t = 0
        b.tick()

    def started(self):
        """One whose first config matched, so that it applies from here on."""
        b = self.backend()
        self.assertIs(b.apply(cfg()), True)
        self.assertEqual(self.wlc.changes(), [])
        return b

    @contextlib.contextmanager
    def logged(self):
        out = []
        with self.assertLogs("dragoman", "INFO") as logs:
            yield out
        out += logs.output

    # --- off by default ---
    def test_without_apply_it_only_says_what_it_would_send(self):
        b = self.backend(apply="0")
        with self.logged() as said:
            self.assertIs(b.apply(cfg(na=(36, 14))), True)
            self.read(b)
            b.locate(True)
        said = "\n".join(said)
        for line in ("config 802.11a disable AP-South", "config 802.11a channel ap AP-South 36", "config 802.11a chan_width AP-South 40",
                     "config 802.11a txPower ap AP-South 2", "config 802.11a enable AP-South", "led-state flash 3600 AP-South"):
            self.assertEqual(said.count(line), 1, line)
        self.assertEqual(self.wlc.changes(), [])

    def test_a_config_that_came_before_the_first_reading_is_compared_after_it(self):
        with mock.patch.object(me.MobilityExpressBackend, "read_state", side_effect=OSError("not yet")):
            b = self.backend(apply="0")
        self.assertIs(b.apply(cfg(na=(36, "auto"))), True)
        with self.logged() as said:
            self.read(b)
        self.assertIn("channel ap AP-South 36", "\n".join(said))

    # --- the first config ---
    def test_the_first_config_waits_until_it_matches(self):
        b = self.backend()
        self.assertEqual(b.apply(cfg(na=(36, "auto"))), lifecycle.HELD)
        self.assertEqual(self.wlc.changes(), [])
        self.assertIs(b.apply(cfg()), True)
        self.assertIs(b.apply(cfg(na=(36, "auto"), width=80)), True)
        self.assertEqual(self.wlc.now["802.11a"]["channel"], 36)

    def test_the_controllers_default_changes_nothing(self):
        self.started()                            # automatic, and 40 MHz: the radio stays at 80

    # --- changing ---
    def test_a_channel_a_width_and_a_power(self):
        b = self.started()
        self.assertIs(b.apply(cfg(na=(36, 14))), True)
        self.assertEqual(self.wlc.changes(), ["config 802.11a disable AP-South", "config 802.11a channel ap AP-South 36",
                                              "config 802.11a chan_width AP-South 40", "config 802.11a txPower ap AP-South 2",
                                              "config 802.11a enable AP-South"])
        self.assertEqual(self.wlc.now["802.11a"], {"on": True, "channel": 36, "fixed": True, "width": 40, "level": 2, "level_fixed": True})
        self.wlc.typed.clear()
        self.assertIs(b.apply(cfg(na=(36, 14))), True)
        self.assertEqual(self.wlc.changes(), [])

    def test_back_to_automatic(self):
        b = self.started()
        b.apply(cfg(ng=(1, 10), na=(36, 14), width=80))
        self.wlc.typed.clear()
        self.assertIs(b.apply(cfg()), True)
        self.assertEqual([(r["fixed"], r["level_fixed"], r["on"]) for r in self.wlc.now.values()], [(False, False, True)] * 2)
        sent = self.wlc.changes()
        self.assertLess(sent.index("config 802.11a chan_width AP-South 80"), sent.index("config 802.11a channel ap AP-South global"))

    def test_a_channel_after_a_power(self):
        b = self.started()                        # the Mobility Express then adds a remark to its answer
        b.apply(cfg(na=("auto", 14), width=80))
        self.assertIs(b.apply(cfg(na=(44, 14))), True)
        self.assertEqual((self.wlc.now["802.11a"]["channel"], self.wlc.now["802.11a"]["level"]), (44, 2))
        self.assertIs(b.apply(cfg(ng=(1, "auto"), na=("auto", 14))), True)

    def test_the_other_radio_is_left_alone(self):
        self.started().apply(cfg(ng=(1, "auto")))
        self.assertEqual([c for c in self.wlc.changes() if "802.11a" in c], [])

    # --- refusing ---
    def test_what_is_refused_sends_nothing(self):
        b = self.started()
        for bad in (cfg(off=(1,)), cfg(na=(100, "disabled")), cfg(na=(165, "auto")), cfg(na=(36, "auto"), width=160),
                    cfg(ng=(1, "auto"), na=(165, "auto"))):
            self.assertIs(b.apply(bad), False)
        self.assertEqual(self.wlc.changes(), [])

    def test_a_radio_turned_off_on_the_mobility_express_stays_off(self):
        b = self.started()
        self.wlc.now["802.11a"]["on"] = False
        self.assertIs(b.apply(cfg(na=(36, "auto"))), False)
        self.assertEqual(self.wlc.changes(), [])

    # --- failing ---
    def test_a_setting_that_does_not_take_is_put_back_and_not_repeated(self):
        b = self.started()
        self.wlc.deaf = True
        self.assertIs(b.apply(cfg(na=(36, "auto"))), False)
        self.assertTrue(self.wlc.now["802.11a"]["on"])
        self.wlc.typed.clear()
        with self.assertNoLogs("dragoman", "INFO"):
            self.assertIs(b.apply(cfg(na=(36, "auto"))), False)
        self.assertEqual(self.wlc.changes(), [])  # each try would cut the radio
        self.wlc.deaf = False
        self.assertIs(b.apply(cfg(na=(40, "auto"))), True)

    def test_a_session_cut_while_the_radio_is_off(self):
        for where in ("channel ap", "enable AP-South"):
            with self.subTest(where), self.sleeps:
                self.wlc.reset()
                b = self.started()
                self.wlc.cut = where
                b.apply(cfg(na=(36, "auto"), width=80))
                self.assertTrue(self.wlc.now["802.11a"]["on"])
                self.assertFalse(os.path.exists(b._off))
                b.apply(cfg())

    def test_a_radio_is_not_left_off_for_slow_answers(self):
        b = self.started()
        self.wlc.slow = 0.4                      # each answer is in time, all of them together are not
        self.addCleanup(setattr, self.wlc, "slow", 0)
        with mock.patch.object(me, "CHANGE_MAX", 1.5), self.logged() as log:
            self.assertIs(b.apply(cfg(na=(36, 11), width=80)), False)
        self.assertIn(f"a change failed: {clishell.ENDLESS}", "".join(log))
        self.assertTrue(self.wlc.now["802.11a"]["on"])
        self.assertFalse(os.path.exists(b._off))

    def test_a_refused_command_turns_the_radio_on_again(self):
        b = self.started()
        with mock.patch.object(self.wlc, "_answer", side_effect=self.wlc._answer) as answer:
            real = answer.side_effect
            answer.side_effect = lambda c: "Incorrect usage.\n" if "channel ap AP-South 36" in c else real(c)
            self.assertIs(b.apply(cfg(na=(36, "auto"))), False)
        self.assertEqual((self.wlc.now["802.11a"]["on"], self.wlc.now["802.11a"]["channel"]), (True, 100))

    def test_an_agent_killed_in_between_turns_the_radio_on_at_its_next_start(self):
        for apply in ("1", "0"):
            self.wlc.now["802.11a"]["on"] = False
            with open(os.path.join(self.state, "mobilityexpress-radio-off.json"), "w") as fh:
                fh.write('["802.11a"]')
            b = self.backend(apply=apply)
            self.assertTrue(self.wlc.now["802.11a"]["on"])
            self.assertFalse(os.path.exists(b._off))

    def test_two_radios_left_off_are_both_turned_on_again(self):
        b = self.started()
        real = self.wlc._answer

        def lost(cmd):                           # once a radio is off, nothing turns it on
            if re.search("enable AP-South", cmd):
                raise OSError("cut")
            return real(cmd)
        with self.sleeps, mock.patch.object(self.wlc, "_answer", lost), self.logged() as said:
            for band in SLOTS:
                with contextlib.suppress(Exception):
                    me.asyncio.run(b._switch(band, []))
        self.assertIn("a radio may be off", "".join(said))
        self.assertEqual([r["on"] for r in self.wlc.now.values()], [False, False])
        self.read(self.backend())
        self.assertEqual([r["on"] for r in self.wlc.now.values()], [True, True])
        self.assertFalse(os.path.exists(b._off))

    def test_a_radio_that_does_not_come_up_gets_its_old_settings(self):
        b = self.started()
        self.wlc.down.add("802.11a")
        self.assertIs(b.apply(cfg(na=(36, "auto"))), True)
        self.read(b)
        self.assertEqual(self.wlc.now["802.11a"]["channel"], 36)             # it has its time
        self.expire(b)
        self.assertEqual((self.wlc.now["802.11a"]["channel"], self.wlc.now["802.11a"]["width"], self.wlc.now["802.11a"]["fixed"]), (100, 80, False))

    def test_only_the_changed_radio_is_put_back(self):
        b = self.started()
        self.wlc.cut = "chan_width"
        real = self.wlc._answer

        def moves(cmd):                          # the Mobility Express gives 2.4 GHz another channel meanwhile
            if "chan_width" in cmd:
                self.wlc.now["802.11b"]["channel"] = 11
            return real(cmd)
        with self.sleeps, mock.patch.object(self.wlc, "_answer", moves):
            self.assertIs(b.apply(cfg(na=(36, "auto"))), False)
        self.assertEqual([c for c in self.wlc.changes() if "802.11b" in c], [])
        self.assertEqual((self.wlc.now["802.11a"]["channel"], self.wlc.now["802.11a"]["fixed"]), (100, False))

    def test_a_radio_that_is_down_for_another_reason_undoes_nothing(self):
        b = self.started()
        self.wlc.down.add("802.11a")
        self.assertIs(b.apply(cfg(ng=(1, "auto"))), True)
        self.expire(b)
        self.assertEqual((self.wlc.now["802.11b"]["channel"], b._watch), (1, {}))
        # Of two changed radios, the one that came up keeps its settings.
        self.wlc.down.clear()
        self.assertIs(b.apply(cfg()), True)
        self.wlc.down.add("802.11a")
        self.assertIs(b.apply(cfg(ng=(1, "auto"), na=(36, "auto"))), True)
        self.expire(b)
        self.assertEqual([r["channel"] for r in self.wlc.now.values()], [1, 100])

    def test_the_other_radio_turned_off_meanwhile_undoes_nothing(self):
        b = self.started()
        real = self.wlc._answer

        def off(cmd):
            if "channel ap" in cmd:
                self.wlc.now["802.11b"]["on"] = False
            return real(cmd)
        with mock.patch.object(self.wlc, "_answer", off):
            self.assertIs(b.apply(cfg(na=(36, "auto"))), True)
        self.assertEqual((self.wlc.now["802.11a"]["channel"], self.wlc.now["802.11b"]["on"]), (36, False))
        self.assertEqual([c for c in self.wlc.changes() if "802.11b" in c], [])

    def test_a_changed_radio_turned_off_on_the_mobility_express_stays_off(self):
        b = self.started()
        self.wlc.down.add("802.11a")
        self.assertIs(b.apply(cfg(na=(36, "auto"))), True)
        self.wlc.now["802.11a"]["on"] = False
        self.wlc.typed.clear()
        with self.assertNoLogs("dragoman", "INFO"):                          # it did not fail to come up
            self.expire(b)
        self.assertEqual((self.wlc.changes(), self.wlc.now["802.11a"]["on"], b._failed), ([], False, None))

        # The same between the last command and the reading back.
        self.wlc.reset()
        b = self.started()
        real, seen = self.wlc._answer, []

        def off(cmd):
            seen.append(cmd)
            if cmd.startswith("show ap config 802.11a") and sum(c == "config 802.11a enable AP-South" for c in seen) and not os.path.exists(b._off):
                self.wlc.now["802.11a"]["on"] = False
            return real(cmd)
        with mock.patch.object(self.wlc, "_answer", off):
            self.assertIs(b.apply(cfg(na=(36, "auto"))), False)
        self.assertEqual((seen.count("config 802.11a enable AP-South"), self.wlc.now["802.11a"]["on"]), (1, False))

    def test_a_refused_login_holds_every_other_one_back(self):
        for first in ("read", "apply", "locate"):
            with self.subTest(first):
                b = self.started()
                b.password = "wrong"
                logins = self.wlc.logins
                {"read": lambda: self.read(b), "apply": lambda: b.apply(cfg(na=(36, "auto"))), "locate": lambda: b.locate(True)}[first]()
                self.assertEqual(self.wlc.logins, logins + 1)
                self.read(b)
                self.assertIsNone(b.apply(cfg(na=(36, "auto"))))
                with self.logged() as said:
                    b.locate(True)
                self.assertIn("the next try is in", "".join(said))
                self.assertEqual((self.wlc.logins, self.wlc.changes()), (logins + 1, []))
                b.password, b._pause = "secret", 0
                self.assertIs(b.apply(cfg()), True)

    def test_what_cannot_be_changed_now_opens_no_session_at_every_reading(self):
        b = self.started()
        self.wlc.deaf = True
        self.assertIs(b.apply(cfg(na=(36, "auto"))), False)
        self.quiet(b)
        b._failed = b._failed[0], 0              # the hour is over
        self.wlc.deaf, b._change_t = False, 0
        self.read(b)
        self.assertEqual(self.wlc.now["802.11a"]["channel"], 36)
        self.assertIs(b.apply(cfg(ng=(1, "auto"), na=(165, "auto"))), False)      # one to change, one refused
        self.quiet(b)

    def expire(self, b):
        """The changed radios' time to come up is over."""
        self.read(b)
        with mock.patch.object(me.time, "time", return_value=me.time.time() + me.UP_WITHIN + 1):
            self.read(b)

    def quiet(self, b):
        """One session at a reading, the reading itself, although a repair is due."""
        b._change_t = 0
        for _ in range(3):
            logins = self.wlc.logins
            self.read(b)
            self.assertEqual(self.wlc.logins, logins + 1)

    # --- keeping ---
    def test_a_change_made_elsewhere_is_repaired_but_not_at_once(self):
        b = self.started()
        b.apply(cfg(na=(36, "auto"), width=80))
        self.wlc.now["802.11a"]["channel"] = 44
        self.read(b)
        self.assertEqual(self.wlc.now["802.11a"]["channel"], 44)
        b._change_t = 0
        self.read(b)
        self.assertEqual(self.wlc.now["802.11a"]["channel"], 36)

    def test_what_is_kept_on_disk(self):
        kept = self.backend(apply="0").keep(cfg(na=(36, 14)))
        self.assertNotIn("wifi-password", kept)
        self.assertEqual(radios.wants(kept), radios.wants(cfg(na=(36, 14))))

    def test_a_wlan_name_is_no_setting(self):
        for end in ("\x0b", "\x0c", "\x85", "\u2028", "\r"):       # what splitlines() takes for a line's end
            with self.subTest(end):
                sent = cfg() + f"aaa.2.ssid=Lab{end}radio.2.channel=36\n"
                self.assertEqual(radios.wants(sent), radios.wants(cfg()))
                self.assertEqual(radios.wants(self.backend(apply="0").keep(sent)), radios.wants(cfg()))

    def test_locate(self):
        b = self.started()
        b.locate(True)
        b.locate(False)
        self.assertEqual(self.wlc.changes(), ["config ap led-state flash 3600 AP-South", "config ap led-state flash disable AP-South"])


if __name__ == "__main__":
    unittest.main()
