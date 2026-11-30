"""Price sources. Anything with price_at(t) and is_on_peak(t) plugs into Simulation."""
from __future__ import annotations

import bisect
import csv
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol

from .config import PeakWindow, ScenarioConfig

# customer_class key -> column label prefix in the Eversource CSV
EVERSOURCE_COLUMNS = {
    "last_resort": "Last Resort Service",
    "residential": "Residential",
    "small_commercial": "Small Commercial & Industrial",
    "large_commercial": "Large Commercial & Industrial",
}


class PriceSchedule(Protocol):
    def price_at(self, t: datetime) -> float: ...
    def is_on_peak(self, t: datetime) -> bool: ...


class FlatTOUPriceSchedule:
    """Two constant rates split by a PeakWindow. Handy for tests / no-data runs."""

    def __init__(self, on_peak_price: float, off_peak_price: float, peak: PeakWindow) -> None:
        self.on_peak_price = on_peak_price
        self.off_peak_price = off_peak_price
        self.peak = peak

    def is_on_peak(self, t: datetime) -> bool:
        return self.peak.is_on_peak(t)

    def price_at(self, t: datetime) -> float:
        return self.on_peak_price if self.is_on_peak(t) else self.off_peak_price


class EversourcePriceSchedule:
    """Daily on/off-peak rates from dataset/Eversource_Peak_Pricing_History.csv.

    The CSV has one row per weekday (MM/DD/YYYY) with on- and off-peak $/kWh for
    four customer classes. Dates without a row (weekends, a few missing
    weekdays) borrow the closest row in the same month, so the monthly
    off-peak rate stays correct; with no row that month, the closest earlier row.
    """

    def __init__(self, path: Path | str, customer_class: str, peak: PeakWindow,
                 holidays: tuple[date, ...] = (), holiday_prices: str = "posted") -> None:
        """Holidays (`holidays`): holiday_prices="posted" (default) uses the price the CSV
        posts for the holiday, and only if it has no row for that day, the last earlier
        non-holiday weekday's on-peak price; "previous_day" always uses the last weekday's.
        Either way the off-peak price stays the month's."""
        if holiday_prices not in ("posted", "previous_day"):
            raise ValueError("holiday_prices must be 'posted' or 'previous_day'")
        if customer_class not in EVERSOURCE_COLUMNS:
            raise ValueError(f"unknown customer_class {customer_class!r}")
        label = EVERSOURCE_COLUMNS[customer_class]
        on_col, off_col = f"{label} On-Peak [$/kWh]", f"{label} Off-Peak [$/kWh]"
        self.peak = peak
        self.holidays = frozenset(holidays)
        self.holiday_prices = holiday_prices
        self._rates: dict[date, tuple[float, float]] = {}

        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            missing = {on_col, off_col} - set(reader.fieldnames or [])
            if missing:
                raise ValueError(f"CSV missing columns: {sorted(missing)}")
            for row in reader:
                raw = (row.get("Date") or "").strip()
                if not raw:
                    continue
                d = datetime.strptime(raw, "%m/%d/%Y").date()
                self._rates[d] = (float(row[on_col]), float(row[off_col]))

        if not self._rates:
            raise ValueError(f"no price rows found in {path}")
        self._dates = sorted(self._rates)
        self.first_date, self.last_date = self._dates[0], self._dates[-1]

    def rates_for(self, d: date) -> tuple[float, float]:
        """(on_peak, off_peak) $/kWh that apply on date d."""
        if d in self.holidays and (self.holiday_prices == "previous_day" or d not in self._rates):
            off = self._posted(d)[1]
            prev = d - timedelta(days=1)
            for _ in range(10):
                if prev not in self.holidays and prev.weekday() < 5 and prev >= self.first_date:
                    return self._posted(prev)[0], off
                prev -= timedelta(days=1)
        return self._posted(d)

    def _posted(self, d: date) -> tuple[float, float]:
        if d in self._rates:
            return self._rates[d]
        if not (self.first_date <= d <= self.last_date):
            raise KeyError(f"{d} is outside the price data ({self.first_date} to {self.last_date})")
        i = bisect.bisect_left(self._dates, d)
        prev_d, next_d = self._dates[i - 1], self._dates[i]
        same_month = [x for x in (prev_d, next_d) if (x.year, x.month) == (d.year, d.month)]
        chosen = min(same_month, key=lambda x: abs((x - d).days)) if same_month else prev_d
        return self._rates[chosen]

    def is_on_peak(self, t: datetime) -> bool:
        return self.peak.is_on_peak(t)

    def price_at(self, t: datetime) -> float:
        on, off = self.rates_for(t.date())
        return on if self.is_on_peak(t) else off

class FixedBlockPriceSchedule:
    """On/off-peak supply prices held fixed for each block of `months` (Jan-Jun,
    Jul-Dec), at the block's average of the daily rates in the price CSV.

    Wraps an EversourcePriceSchedule, so it plugs in anywhere a PriceSchedule does."""

    def __init__(self, base: EversourcePriceSchedule, months: int = 6) -> None:
        if 12 % months:
            raise ValueError("months must divide 12")
        self.base = base
        self.peak = base.peak                    # site_peak_hour() in commute.py reads this
        self.months = months
        self._cache: dict[tuple[int, int], tuple[float, float]] = {}

    def rates_for(self, d: date) -> tuple[float, float]:
        """(on_peak, off_peak) $/kWh for the block containing d."""
        if not (self.base.first_date <= d <= self.base.last_date):
            return self.base.rates_for(d)        # raises the same KeyError past the data
        first_month = (d.month - 1) // self.months * self.months + 1
        key = (d.year, first_month)
        if key not in self._cache:
            rows = [v for k, v in self.base._rates.items()
                    if k.year == d.year and first_month <= k.month < first_month + self.months]
            self._cache[key] = (sum(r[0] for r in rows) / len(rows),
                                sum(r[1] for r in rows) / len(rows))
        return self._cache[key]

    def is_on_peak(self, t: datetime) -> bool:
        return self.peak.is_on_peak(t)

    def price_at(self, t: datetime) -> float:
        on, off = self.rates_for(t.date())
        return on if self.is_on_peak(t) else off

def build_price_schedule(cfg: ScenarioConfig) -> PriceSchedule:
    if cfg.price_csv is not None:
        return EversourcePriceSchedule(cfg.price_csv, cfg.customer_class, cfg.peak)
    return FlatTOUPriceSchedule(cfg.fallback_on_peak_price, cfg.fallback_off_peak_price, cfg.peak)


class DeliveredPriceSchedule:
    """Supply price plus a delivery charge that depends on on/off-peak."""

    def __init__(self, supply: PriceSchedule, on_peak_delivery: float, off_peak_delivery: float) -> None:
        self.supply = supply
        self.on_peak_delivery = on_peak_delivery
        self.off_peak_delivery = off_peak_delivery

    def is_on_peak(self, t: datetime) -> bool:
        return self.supply.is_on_peak(t)

    def price_at(self, t: datetime) -> float:
        on = self.supply.is_on_peak(t)
        return self.supply.price_at(t) + (self.on_peak_delivery if on else self.off_peak_delivery)
