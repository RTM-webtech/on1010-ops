"""Tests for on1010_qa_audit.py. No network: every site answer is faked.

Run:  python3 -m unittest test_on1010_qa_audit -v
"""

import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import on1010_qa_audit as qa

FULL = "<p>" + "word " * 900 + "</p>"
TEASER = "<p>" + "word " * 120 + "</p>"


def post(pid, date, body=FULL):
    return {"id": pid, "date": date, "date_gmt": date, "link": f"https://example.test/{pid}",
            "title": {"rendered": f"Post {pid}"}, "content": {"rendered": body}}


def frozen(iso_utc):
    """A datetime class whose now() is fixed. Everything else behaves normally."""
    fixed = datetime.fromisoformat(iso_utc).replace(tzinfo=timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
    return Frozen


class AuditCase(unittest.TestCase):
    def setUp(self):
        qa.findings.clear()
        self.site = {}
        patcher = mock.patch.object(qa, "get", self.fake_get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_get(self, path, **params):
        rows = self.site.get(int(params["categories"]), [])
        rows = sorted(rows, key=lambda p: p["date"] or "9999", reverse=True)
        return rows[:params.get("per_page", 10)]

    def run_at(self, check, iso_utc):
        with mock.patch.object(qa, "datetime", frozen(iso_utc)):
            check()
        return [f["title"] for f in qa.findings]


class FreedPosts(AuditCase):
    def test_freed_archive_raises_nothing(self):
        start = datetime(2026, 12, 16, 5, 12)
        self.site[104] = [post(i, (start - timedelta(weeks=i)).isoformat()) for i in range(26)]
        self.site[101] = [post(100 + m, f"2026-0{m}-01T02:02:00") for m in (4, 5, 6)]
        qa.check_premium_sealed()
        self.assertEqual(qa.findings, [])

    def test_last_free_day_is_free_and_next_day_is_checked(self):
        self.site[104] = [post(1, "2026-12-17T23:59:00"), post(2, "2026-12-18T00:00:00")]
        qa.check_premium_sealed()
        self.assertEqual(len(qa.findings), 1)
        self.assertIn("Post 2 ", qa.findings[0]["detail"])


class RealLeak(AuditCase):
    def test_new_full_post_in_each_paid_category_alarms(self):
        for cat, name in qa.PREMIUM_CATS.items():
            with self.subTest(name):
                qa.findings.clear()
                self.site = {cat: [post(1, "2027-01-01T01:00:00"), post(2, "2026-12-02T05:00:00")]}
                qa.check_premium_sealed()
                self.assertEqual([f["title"] for f in qa.findings], [f"PAID CONTENT IS PUBLIC: {name}"])
                self.assertEqual(qa.findings[0]["severity"], "HIGH")

    def test_new_teaser_is_quiet(self):
        self.site[104] = [post(1, "2027-01-06T05:00:00", TEASER)]
        qa.check_premium_sealed()
        self.assertEqual(qa.findings, [])

    def test_post_with_no_date_is_checked(self):
        self.site[104] = [post(1, None)]
        qa.check_premium_sealed()
        self.assertEqual(len(qa.findings), 1)

    def test_steps_do_not_relock_the_archive(self):
        self.site[104] = [post(1, "2027-01-06T05:00:00")]
        qa.check_premium_sealed()
        self.assertIn("Do not switch on", qa.findings[0]["action"])


class MissedEditions(AuditCase):
    THU = "2026-12-24T13:35:00"  # Thursday, 8:35 AM Eastern

    def test_paused_memo_is_quiet(self):
        self.site[104] = [post(1, "2026-12-16T10:12:00")]
        self.assertEqual(self.run_at(qa.check_memo_fresh, self.THU), [])

    def test_memo_alarm_returns_when_the_pause_ends(self):
        self.site[104] = [post(1, "2026-12-16T10:12:00")]
        with mock.patch.object(qa, "PAUSED_CATS", set()):
            self.assertEqual(self.run_at(qa.check_memo_fresh, self.THU),
                             ["THE MEMO MISSED ITS WEDNESDAY SEND"])

    def test_missed_bell_alarms(self):
        self.site[99] = [post(1, "2026-12-23T11:01:00")]
        self.assertEqual(self.run_at(qa.check_bell_published, self.THU),
                         ["THE MORNING BELL DID NOT PUBLISH TODAY"])

    def test_published_bell_is_quiet(self):
        self.site[99] = [post(1, "2026-12-24T11:01:00")]
        self.assertEqual(self.run_at(qa.check_bell_published, self.THU), [])

    def test_missed_sunday_brief_alarms(self):
        self.site[103] = [post(1, "2026-12-13T12:00:00")]
        self.assertEqual(self.run_at(qa.check_long_view_fresh, "2026-12-21T13:35:00"),
                         ["THE LONG VIEW MISSED ITS SUNDAY SEND"])


if __name__ == "__main__":
    unittest.main()
