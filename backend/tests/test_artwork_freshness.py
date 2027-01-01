import unittest
from datetime import datetime, timezone

from core.artwork_freshness import artwork_expiry


class ArtworkExpiryTests(unittest.TestCase):
    release = {"release_date": "2026-01-10", "release_date_precision": "day"}

    def expiry_hours(self, observed):
        fetched = datetime.fromisoformat(observed).replace(tzinfo=timezone.utc)
        expiry = artwork_expiry(self.release, fetched)
        return (expiry - fetched).total_seconds() / 3600

    def test_pre_release_window_is_twice_daily(self):
        self.assertEqual(self.expiry_hours("2026-01-09T12:00:00"), 12)

    def test_release_days_zero_through_two_are_twelve_hours(self):
        for day in (10, 11, 12):
            self.assertEqual(self.expiry_hours(f"2026-01-{day:02}T12:00:00"), 12)

    def test_day_three_through_six_are_daily(self):
        for day in (13, 16):
            self.assertEqual(self.expiry_hours(f"2026-01-{day:02}T12:00:00"), 24)

    def test_day_seven_through_twenty_nine_are_three_days(self):
        for date in ("2026-01-17", "2026-02-08"):
            self.assertEqual(self.expiry_hours(f"{date}T12:00:00"), 72)

    def test_day_thirty_and_older_intervals_are_preserved(self):
        self.assertEqual(self.expiry_hours("2026-02-09T12:00:00"), 168)
        self.assertEqual(self.expiry_hours("2026-07-09T12:00:00"), 720)

    def test_uncertain_release_keeps_three_day_cadence(self):
        fetched = datetime(2026, 8, 1, tzinfo=timezone.utc)
        release = {"release_date": "2026", "release_date_precision": "year"}
        self.assertEqual((artwork_expiry(release, fetched) - fetched).days, 3)

    def test_far_future_release_keeps_fourteen_day_schedule(self):
        fetched = datetime(2025, 1, 1, tzinfo=timezone.utc)
        release = {"release_date": "2026-06-01", "release_date_precision": "day"}
        self.assertEqual((artwork_expiry(release, fetched) - fetched).days, 14)


if __name__ == "__main__":
    unittest.main()
