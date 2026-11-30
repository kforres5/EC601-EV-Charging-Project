"""Boston station defaults (AFDC), holiday prices and the large C&I peak window."""
import importlib.util
import unittest
from datetime import date, datetime

from ev_charging.config import (LARGE_CI_PEAK, CommuteConfig, PeakWindow, PublicStationConfig,
                                default_public_stations, is_us_daylight_time, standard_holidays)
from ev_charging.paths import BOSTON_CHARGERS_CSV, EVERSOURCE_CSV, REPO_ROOT
from ev_charging.pricing import EversourcePriceSchedule


class TestHolidayPrices(unittest.TestCase):
    def setUp(self):
        self.h = standard_holidays([2025])
        sched = lambda rule, h=self.h: EversourcePriceSchedule(EVERSOURCE_CSV, "residential", PeakWindow(),
                                                               holidays=h, holiday_prices=rule)
        self.posted, self.prev = sched("posted"), sched("previous_day")
        self.raw = sched("posted", ())                     # no holidays: plain CSV lookup

    def test_posted_price_when_the_csv_has_the_holiday(self):
        thanksgiving = date(2025, 11, 27)                  # the CSV has a row for it
        self.assertEqual(self.posted.rates_for(thanksgiving), (0.10886, 0.08615))
        # previous_day ignores it and takes Wednesday's
        self.assertEqual(self.prev.rates_for(thanksgiving)[0], self.raw.rates_for(date(2025, 11, 26))[0])

    def test_last_weekday_when_the_csv_has_no_row(self):
        # every weekday holiday in the data has a posted row (July 4 2025 included); 9/30/2025 is
        # a weekday the CSV skips, so make it a holiday to test the fallback
        missing = date(2025, 9, 30)
        for rule in ("posted", "previous_day"):
            sched = EversourcePriceSchedule(EVERSOURCE_CSV, "residential", PeakWindow(),
                                            holidays=(missing,), holiday_prices=rule)
            on, off = sched.rates_for(missing)
            self.assertEqual(on, self.raw.rates_for(date(2025, 9, 29))[0])
            self.assertEqual(off, self.raw.rates_for(missing)[1])           # off-peak: that month's
        # previous_day on a Friday holiday takes Thursday's, a Monday one the Friday before
        self.assertEqual(self.prev.rates_for(date(2025, 7, 4))[0], self.raw.rates_for(date(2025, 7, 3))[0])
        self.assertEqual(self.prev.rates_for(date(2025, 9, 1))[0], self.raw.rates_for(date(2025, 8, 29))[0])
        self.assertEqual(self.posted.rates_for(date(2025, 7, 4)), self.raw.rates_for(date(2025, 7, 4)))

    def test_ordinary_days_unchanged(self):
        for d in (date(2025, 7, 3), date(2025, 7, 7), date(2025, 11, 26)):
            self.assertEqual(self.posted.rates_for(d), self.raw.rates_for(d))
            self.assertEqual(self.prev.rates_for(d), self.raw.rates_for(d))

    def test_config(self):
        c = CommuteConfig()
        self.assertEqual(c.holiday_prices, "posted")
        self.assertIn(date(2025, 7, 4), c.holidays)
        with self.assertRaises(ValueError):
            CommuteConfig(holiday_prices="free")
        with self.assertRaises(ValueError):
            EversourcePriceSchedule(EVERSOURCE_CSV, "residential", PeakWindow(), holiday_prices="free")


class TestLargeCIPeak(unittest.TestCase):
    def test_daylight_time(self):
        self.assertFalse(is_us_daylight_time(datetime(2025, 3, 9, 1, 59)))
        self.assertTrue(is_us_daylight_time(datetime(2025, 3, 9, 3, 0)))
        self.assertTrue(is_us_daylight_time(datetime(2025, 11, 2, 1, 0)))
        self.assertFalse(is_us_daylight_time(datetime(2025, 11, 2, 2, 0)))
        self.assertFalse(is_us_daylight_time(datetime(2026, 1, 6, 12)))

    def test_window_moves_an_hour_in_summer(self):
        summer, winter = datetime(2025, 7, 7), datetime(2026, 1, 6)        # Mon, Tue
        on = lambda t, h: LARGE_CI_PEAK.is_on_peak(t.replace(hour=h))
        self.assertEqual([on(summer, h) for h in (12, 13, 20, 21)], [False, True, True, False])
        self.assertEqual([on(winter, h) for h in (11, 12, 19, 20)], [False, True, True, False])
        self.assertFalse(LARGE_CI_PEAK.is_on_peak(datetime(2025, 7, 12, 15)))   # Saturday
        self.assertTrue(LARGE_CI_PEAK.is_on_peak(summer.replace(hour=LARGE_CI_PEAK.reference_hour)))
        self.assertTrue(LARGE_CI_PEAK.is_on_peak(winter.replace(hour=LARGE_CI_PEAK.reference_hour)))
        # residential / small C&I window stays put
        self.assertTrue(PeakWindow().is_on_peak(summer.replace(hour=12)))
        self.assertFalse(PeakWindow().is_on_peak(summer.replace(hour=20)))

    def test_large_ci_and_last_resort_use_it(self):
        overrides = dict(CommuteConfig().peak_overrides)
        self.assertIs(overrides["large_commercial"], LARGE_CI_PEAK)
        self.assertIs(overrides["last_resort"], LARGE_CI_PEAK)
        with self.assertRaises(ValueError):
            PeakWindow(start_hour=12, end_hour=24, daylight_shift_hours=1)


class TestBostonStations(unittest.TestCase):
    def test_defaults(self):
        l2, dc = default_public_stations()
        self.assertEqual((l2.num_chargers, l2.detour_minutes, l2.detour_miles), (4, 2, 0.34))
        self.assertEqual((dc.num_chargers, dc.detour_minutes, dc.detour_miles), (4, 6, 1.06))
        for st in (l2, dc):
            self.assertEqual((st.way_home_extra_minutes, st.way_home_extra_miles), (1, 0.2))
        with self.assertRaises(ValueError):
            PublicStationConfig(way_home_extra_miles=-1)

    def test_script_reproduces_the_defaults(self):
        spec = importlib.util.spec_from_file_location("bbs", REPO_ROOT / "scripts" / "build_boston_stations.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sites = mod.load_sites(BOSTON_CHARGERS_CSV)
        self.assertGreater(len(sites), 1000)
        res = mod.summary(sites, 10.8)
        l2, dc = default_public_stations()
        for key, st in (("L2", l2), ("DCFC", dc)):
            self.assertEqual(res[key]["detour_miles"], st.detour_miles)
            self.assertEqual(res[key]["detour_minutes"], st.detour_minutes)
            self.assertEqual(res[key]["way_home_extra_miles"], st.way_home_extra_miles)
            self.assertEqual(res[key]["way_home_extra_minutes"], st.way_home_extra_minutes)
            self.assertEqual(res[key]["median_ports_per_site"], st.num_chargers)


if __name__ == "__main__":
    unittest.main()
