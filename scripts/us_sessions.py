"""Completed NYSE cash equity sessions for the 00:00 UTC research batch."""
from datetime import date, timedelta


# New York dates with no regular session. Early closes remain trading days.
# 2025 calendar and the additional January 9 closure:
# https://www.nyse.com/publicdocs/ICE_NYSE_2025_Yearly_Trading_Calendar.pdf
# https://www.nyse.com/publicdocs/nyse/markets/american-options/rule-interpretations/2025/National_Day_of_Mourning_20250102.pdf
# 2026–2028 published holidays: https://www.nyse.com/trade/hours-calendars
# Extend only with complete schedules. Update for unscheduled closures.
_CLOSED = {
    2025: {(1, 1), (1, 9), (1, 20), (2, 17), (4, 18), (5, 26), (6, 19),
           (7, 4), (9, 1), (11, 27), (12, 25)},
    2026: {(1, 1), (1, 19), (2, 16), (4, 3), (5, 25), (6, 19),
           (7, 3), (9, 7), (11, 26), (12, 25)},
    2027: {(1, 1), (1, 18), (2, 15), (3, 26), (5, 31), (6, 18),
           (7, 5), (9, 6), (11, 25), (12, 24)},
    2028: {(1, 17), (2, 21), (4, 14), (5, 29), (6, 19),
           (7, 4), (9, 4), (11, 23), (12, 25)},
}


def previous_session(day: date) -> date | None:
    """Return the latest NYSE date closed by 08:00 Beijing, or None outside coverage."""
    # Both winter and summer regular sessions end before the next UTC midnight.
    while day > date.min:
        day -= timedelta(days=1)
        closures = _CLOSED.get(day.year)
        if closures is None:
            return None
        if day.weekday() < 5 and (day.month, day.day) not in closures:
            return day
    return None
