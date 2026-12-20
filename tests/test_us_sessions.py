"""NYSE session dates for daily reports, independent of the local timezone."""
from datetime import date, timedelta
import unittest

from scripts.us_sessions import previous_session


class SessionTests(unittest.TestCase):
    def test_last_completed_session_before_utc_midnight(self):
        for batch, session in (
            ("2025-01-10", "2025-01-08"),  # Additional closure.
            ("2025-03-10", "2025-03-07"),  # DST weekend.
            ("2025-03-11", "2025-03-10"),
            ("2025-04-22", "2025-04-21"),
            ("2026-01-02", "2025-12-31"),
            ("2026-04-06", "2026-04-02"),  # Good Friday plus weekend.
            ("2026-07-06", "2026-07-02"),
            ("2027-06-21", "2027-06-17"),
            ("2027-07-06", "2027-07-02"),
            ("2027-12-27", "2027-12-23"),
            ("2028-01-03", "2027-12-31"),  # No substitute holiday for Jan 1.
            ("2028-03-01", "2028-02-29"),
            ("2029-01-01", "2028-12-29"),
        ):
            with self.subTest(batch=batch):
                self.assertEqual(previous_session(date.fromisoformat(batch)), date.fromisoformat(session))

    def test_early_close_and_open_bank_holidays_count(self):
        for value in ("2025-07-03", "2026-11-11", "2026-11-27", "2026-12-24",
                      "2027-11-26", "2028-07-03", "2028-11-24"):
            session = date.fromisoformat(value)
            self.assertEqual(previous_session(session + timedelta(days=1)), session)

    def test_no_guess_if_search_requires_an_unpublished_year(self):
        for day in (date.min, date(2024, 9, 3), date(2025, 1, 2), date(2029, 1, 2)):
            self.assertIsNone(previous_session(day))

    def test_session_counts_match_cash_equity_calendar(self):
        # NYSE US Cash Equities: https://www.nyse.com/publicdocs/Trading_Days.pdf
        for year, expected in (
            (2025, [20, 19, 21, 21, 21, 20, 22, 21, 21, 23, 19, 22]),
            (2026, [20, 19, 22, 21, 20, 21, 22, 21, 21, 22, 20, 22]),
            (2027, [19, 19, 22, 22, 20, 21, 21, 22, 21, 21, 21, 22]),
            (2028, [20, 20, 23, 19, 22, 21, 20, 23, 20, 22, 21, 20]),
        ):
            totals = [0] * 12
            day = date(year, 1, 1)
            while day.year == year:
                if previous_session(day + timedelta(days=1)) == day:
                    totals[day.month - 1] += 1
                day += timedelta(days=1)
            self.assertEqual(totals, expected, year)


if __name__ == "__main__":
    unittest.main()
