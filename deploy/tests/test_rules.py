"""Unit tests for deploy/vm/agent/rules.py (stdlib only). Ported from infra/tests.

    python -m unittest discover -s deploy/tests -v      (from the repo root)
"""
import os
import sys
import unittest
from datetime import datetime, time, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "vm", "agent"))
import rules  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # noqa: BLE001 - Windows without tzdata; IST has no DST
    IST = timezone(timedelta(hours=5, minutes=30), "IST")
CFG = rules.Config(holidays=frozenset({"2026-12-25", "2026-11-24"}))


def ist(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=IST)


# 2026-11-20 Fri, 21 Sat, 22 Sun, 23 Mon, 24 Tue (holiday in CFG), 25 Wed
class Calendar(unittest.TestCase):
    def test_trading_day(self):
        self.assertTrue(rules.is_trading_day(ist(2026, 11, 20).date(), CFG))
        self.assertFalse(rules.is_trading_day(ist(2026, 11, 21).date(), CFG))
        self.assertFalse(rules.is_trading_day(ist(2026, 11, 24).date(), CFG))

    def test_next_trading_day_skips_weekend_and_holiday(self):
        self.assertEqual(rules.next_trading_day(ist(2026, 11, 20).date(), CFG), ist(2026, 11, 23).date())
        self.assertEqual(rules.next_trading_day(ist(2026, 11, 23).date(), CFG), ist(2026, 11, 25).date())

    def test_holidays_missing(self):
        self.assertFalse(rules.holidays_missing_for(2026, CFG))
        self.assertTrue(rules.holidays_missing_for(2027, CFG))


class ParseTime(unittest.TestCase):
    def test_accepted(self):
        for s, want in [("14:25", time(14, 25)), ("14.25", time(14, 25)), ("1425", time(14, 25)),
                        ("925", time(9, 25)), ("2:25pm", time(14, 25)), ("2:25 PM", time(14, 25)),
                        ("2pm", time(14, 0)), ("12:05pm", time(12, 5)), ("09:15", time(9, 15))]:
            self.assertEqual(rules.parse_time(s), want, s)

    def test_rejected(self):
        for s in ["", "14", "25:00", "14:60", "abc", "13pm", "1:5", "12345"]:
            self.assertIsNone(rules.parse_time(s), s)


class ParseCommand(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(rules.parse_command("/autostop 14:25"), ("autostop", "14:25"))
        self.assertEqual(rules.parse_command("/auto_stop@MyBot 14:25"), ("autostop", "14:25"))
        self.assertEqual(rules.parse_command("/START force"), ("start", "force"))
        self.assertEqual(rules.parse_command("hello"), (None, "hello"))


class Start(unittest.TestCase):
    def test_window(self):
        self.assertEqual(rules.start_decision(ist(2026, 11, 20, 5, 59), CFG), "closed")
        self.assertEqual(rules.start_decision(ist(2026, 11, 20, 6, 0), CFG), "ok")
        self.assertEqual(rules.start_decision(ist(2026, 11, 20, 15, 30), CFG), "ok")
        self.assertEqual(rules.start_decision(ist(2026, 11, 20, 15, 31), CFG), "closed")

    def test_no_market(self):
        self.assertEqual(rules.start_decision(ist(2026, 11, 21, 10), CFG), "no_market")
        self.assertEqual(rules.start_decision(ist(2026, 11, 24, 10), CFG), "no_market")

    def test_force(self):
        self.assertEqual(rules.force_decision(ist(2026, 11, 20, 11), CFG), "use_start")
        self.assertEqual(rules.force_decision(ist(2026, 11, 21, 11), CFG), "ok")
        self.assertEqual(rules.force_decision(ist(2026, 11, 20, 18), CFG), "ok")

    def test_force_times_and_extend(self):
        stop, mx = rules.force_times(ist(2026, 11, 21, 10, 7), CFG)
        self.assertEqual((stop, mx), (ist(2026, 11, 21, 12, 7), ist(2026, 11, 21, 16, 7)))
        self.assertEqual(rules.force_extend(stop, mx), ist(2026, 11, 21, 13, 7))
        self.assertEqual(rules.force_extend(ist(2026, 11, 21, 15, 37), mx), mx)
        self.assertIsNone(rules.force_extend(mx, mx))

    def test_force_superseded(self):
        started = ist(2026, 11, 20, 5, 0)
        self.assertFalse(rules.force_superseded(started, ist(2026, 11, 20, 6, 44), CFG))
        self.assertTrue(rules.force_superseded(started, ist(2026, 11, 20, 6, 45), CFG))
        # weekend: never handed over
        self.assertFalse(rules.force_superseded(ist(2026, 11, 21, 7), ist(2026, 11, 21, 9), CFG))
        # evening start on a trading day: next day's start does not count (different date)
        self.assertFalse(rules.force_superseded(ist(2026, 11, 20, 18), ist(2026, 11, 20, 19), CFG))
        self.assertEqual(rules.force_hands_over(started, ist(2026, 11, 20, 9), CFG), ist(2026, 11, 20, 6, 45))
        self.assertIsNone(rules.force_hands_over(ist(2026, 11, 20, 4), ist(2026, 11, 20, 6, 44), CFG))

    def test_next_scheduled_stop(self):
        self.assertEqual(rules.next_scheduled_stop(ist(2026, 11, 20, 18), CFG), ist(2026, 11, 23, 17, 30))
        self.assertEqual(rules.next_scheduled_stop(ist(2026, 11, 20, 10), CFG), ist(2026, 11, 20, 17, 30))


class Autostop(unittest.TestCase):
    def test_today(self):
        t, err = rules.resolve_autostop(ist(2026, 11, 20, 10), time(14, 25), CFG)
        self.assertEqual((t, err), (ist(2026, 11, 20, 14, 25), ""))

    def test_window_edges(self):
        now = ist(2026, 11, 20, 8, 30)
        self.assertEqual(rules.resolve_autostop(now, time(9, 15), CFG)[0], ist(2026, 11, 20, 9, 15))
        self.assertEqual(rules.resolve_autostop(now, time(15, 30), CFG)[0], ist(2026, 11, 20, 15, 30))
        self.assertIsNone(rules.resolve_autostop(now, time(9, 14), CFG)[0])
        t, err = rules.resolve_autostop(now, time(15, 31), CFG)
        self.assertIsNone(t)
        self.assertIn("after market close", err)

    def test_past_or_too_close(self):
        self.assertIsNone(rules.resolve_autostop(ist(2026, 11, 20, 14, 30), time(14, 25), CFG)[0])
        self.assertIsNone(rules.resolve_autostop(ist(2026, 11, 20, 14, 24), time(14, 25), CFG)[0])
        self.assertIsNotNone(rules.resolve_autostop(ist(2026, 11, 20, 14, 22), time(14, 25), CFG)[0])

    def test_next_trading_day(self):
        # after close Friday -> Monday; Monday after close -> Wednesday (Tue holiday)
        self.assertEqual(rules.resolve_autostop(ist(2026, 11, 20, 16), time(14, 25), CFG)[0],
                         ist(2026, 11, 23, 14, 25))
        self.assertEqual(rules.resolve_autostop(ist(2026, 11, 21, 10), time(14, 25), CFG)[0],
                         ist(2026, 11, 23, 14, 25))
        self.assertEqual(rules.resolve_autostop(ist(2026, 11, 23, 15, 45), time(10, 0), CFG)[0],
                         ist(2026, 11, 25, 10, 0))

    def test_postpone(self):
        self.assertEqual(rules.postpone(ist(2026, 11, 20, 14, 25), 15, CFG), ist(2026, 11, 20, 14, 40))
        self.assertEqual(rules.postpone(ist(2026, 11, 20, 15, 20), 15, CFG), ist(2026, 11, 20, 15, 30))
        self.assertIsNone(rules.postpone(ist(2026, 11, 20, 15, 30), 15, CFG))

    def test_quick_choices(self):
        labels = [lbl for lbl, _ in rules.quick_choices(ist(2026, 11, 20, 14, 50), CFG)]
        self.assertEqual(labels, ["+30 min (15:20)", "15:00", "15:15", "15:25"])
        # +1h would be 15:50 -> beyond close, dropped
        late = [t for _, t in rules.quick_choices(ist(2026, 11, 20, 15, 26), CFG)]
        self.assertTrue(all(t.date() != ist(2026, 11, 20).date() for t in late))


class HolidayCsv(unittest.TestCase):
    def test_nse_layout(self):
        text = ("Sr. No,Date,Day,Description,type\n1,15-Jan-2026,Thursday,Election\n"
                "2,26-Jan-2026,Monday,Republic Day\n3,bad,Tuesday,x\n")
        self.assertEqual(rules.parse_holiday_csv(text), {"2026-01-15", "2026-01-26"})
        self.assertEqual(rules.parse_holiday_csv("holiday_date\n2027-01-26\n"), {"2027-01-26"})
        self.assertEqual(rules.parse_holiday_csv(""), set())


class Callback(unittest.TestCase):
    def test_roundtrip_and_limit(self):
        data = rules.make_cb("pp", 1790000000, "1790000000")
        self.assertEqual(rules.parse_cb(data), ("pp", 1790000000, "1790000000"))
        self.assertLessEqual(len(data.encode()), 64)
        self.assertEqual(rules.parse_cb("junk"), ("", 0, ""))
        with self.assertRaises(ValueError):
            rules.make_cb("x", 1, "a" * 70)


if __name__ == "__main__":
    unittest.main()
