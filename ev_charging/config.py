"""Scenario / Config module: every tunable assumption lives here."""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional


from .driver import DriverProfile
from .paths import EVERSOURCE_CSV
from .vehicle import VehicleSpec, default_vehicle

CUSTOMER_CLASSES = ("residential", "small_commercial", "large_commercial", "last_resort")
HUB_LOCATIONS = ("work", "home")
CHARGER_TYPES = ("AC", "DC")

# Eversource CT rate used for a hub's delivery/demand charges when site_rate is None,
# by the hub's customer class. Large C&I / Last Resort customers are really on Rates
# 41/55-58, which aren't in our rate summary; Rate 35 (Intermediate) is the closest.
DEFAULT_SITE_RATE = {"residential": "7", "small_commercial": "27",
                     "large_commercial": "35", "last_resort": "35"}

# Share of residential charging done on Level 1 vs Level 2 (dataset/home_charging.txt;
# NREL ATB 2024 and Joule 2020), among drivers who have a home charger.
HOME_CHARGER_MIX = {"L1": 0.16, "L2": 0.84}
NO_HOME_SHARE = {"national": 0.10}           # add "CT" / "Boston" from the NREL county data
# Home charger power (grid side): Level 1 = 120 V / 12 A, Level 2 = 240 V / 30 A.
HOME_CHARGER_KW = {"L1": 1.4, "L2": 7.2}
HOME_CHARGER_TYPES = ("L2", "L1", "none")
PRICE_MODES = ("variable", "fixed_tou")


@dataclass(frozen=True)
class PeakWindow:
    """Which hours are billed at the on-peak rate.

    Default: Eversource Connecticut time-of-use peak, weekdays 12:00-20:00
    (Rate 7 residential and Rate 27 small business; the CSV is Eversource CT
    Variable Peak Pricing). Weekends are off-peak all day. The tariffs name no
    holidays, so holidays are ordinary weekdays here (`holidays` stays empty;
    holiday *prices* are handled by CommuteConfig.holiday_prices).
    `daylight_shift_hours` moves the window during US daylight saving time: the
    large C&I rates (Rate 56 / 58) are on-peak 12:00-20:00 in standard time and
    13:00-21:00 in daylight time (LARGE_CI_PEAK).
    """
    start_hour: int = 12         # inclusive (standard time)
    end_hour: int = 20           # exclusive (standard time)
    weekdays_only: bool = True
    holidays: tuple[date, ...] = ()
    daylight_shift_hours: int = 0

    def __post_init__(self) -> None:
        if not (0 <= self.start_hour < self.end_hour <= 24):
            raise ValueError("need 0 <= start_hour < end_hour <= 24")
        if not 0 <= self.end_hour + self.daylight_shift_hours <= 24 or self.daylight_shift_hours < 0:
            raise ValueError("daylight_shift_hours must keep the window inside the day")

    @property
    def reference_hour(self) -> int:
        """An hour that is on-peak in both standard and daylight time."""
        return self.start_hour + self.daylight_shift_hours

    def is_on_peak(self, t: datetime) -> bool:
        if self.weekdays_only and t.weekday() >= 5:
            return False
        if t.date() in self.holidays:
            return False
        shift = self.daylight_shift_hours if self.daylight_shift_hours and is_us_daylight_time(t) else 0
        return self.start_hour + shift <= t.hour < self.end_hour + shift


def is_us_daylight_time(t: datetime) -> bool:
    """US daylight saving time: 2 a.m. on the second Sunday of March to 2 a.m. on the
    first Sunday of November (clock time, no time zones in the simulation)."""
    begin = datetime.combine(_nth_weekday(t.year, 3, 6, 2), datetime.min.time()).replace(hour=2)
    end = datetime.combine(_nth_weekday(t.year, 11, 6, 1), datetime.min.time()).replace(hour=2)
    return begin <= t < end


# Eversource CT large C&I time-of-use (Rate 58, and Rate 56 for 350-1,000 kW): on-peak
# weekdays 12:00-20:00 in standard time, 13:00-21:00 in daylight time. Used for the
# large C&I and Last Resort supply prices (the DC fast station buys large C&I supply).
LARGE_CI_PEAK = PeakWindow(start_hour=12, end_hour=20, daylight_shift_hours=1)
HOLIDAY_PRICE_RULES = ("posted", "previous_day")


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """n-th given weekday of the month (Mon=0); n=-1 means the last one."""
    if n > 0:
        d = date(year, month, 1)
        return d + timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))
    d = date(year, month, calendar.monthrange(year, month)[1])
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def standard_holidays(years) -> tuple[date, ...]:
    """New Year's, Memorial Day, July 4, Labor Day, Thanksgiving, Christmas.
    A Sunday holiday moves to Monday. CONFIRM the list against the tariff text."""
    out = []
    for y in years:
        for d in (date(y, 1, 1), _nth_weekday(y, 5, 0, -1), date(y, 7, 4),
                  _nth_weekday(y, 9, 0, 1), _nth_weekday(y, 11, 3, 4), date(y, 12, 25)):
            out.append(d + timedelta(days=1) if d.weekday() == 6 else d)
    return tuple(sorted(out))


@dataclass(frozen=True)
class ScenarioConfig:
    # --- time ---
    start: datetime = datetime(2025, 7, 1, 0, 0)
    end: datetime = datetime(2025, 7, 3, 0, 0)        # hard stop for a run
    step_minutes: int = 15

    # --- hub (spec: 1 hub with M chargers) ---
    num_chargers: int = 1                              # M
    charger_kw: float = 7.2                            # charger rating (grid side)
    charger_type: str = "AC"                           # "AC" (Level 1/2) or "DC" (fast)
    hub_location: str = "work"                         # where the hub is, for EVs with a driver

    # --- drivers (constant schedule for now; see ev_charging/driver.py) ---
    driver: DriverProfile = field(default_factory=DriverProfile)

    # --- "move your car" rule for EVs with a driver ---
    # Once a car reaches its target charge it must leave the charger within this
    # many minutes; it then parks in a regular spot and can't plug back in until
    # the driver leaves and comes back. None turns the rule off.
    move_window_minutes: Optional[int] = 60
    move_rule_at: tuple[str, ...] = ("work",)          # hub locations where the rule applies

    # --- EVs (spec: all identical; default = Honda Prologue AWD, see vehicle.py) ---
    vehicle: VehicleSpec = field(default_factory=default_vehicle)
    battery_kwh: Optional[float] = None                # None -> vehicle.battery_kwh
    kwh_per_mile: Optional[float] = None               # None -> vehicle.kwh_per_mile
    charging_efficiency: float = 1.0                   # 1.0 = no losses

    # --- pricing ---
    price_csv: Optional[Path] = EVERSOURCE_CSV         # None -> flat TOU rates below
    customer_class: str = "residential"                # see CUSTOMER_CLASSES
    peak: PeakWindow = field(default_factory=PeakWindow)
    fallback_on_peak_price: float = 0.35               # used only when price_csv is None
    fallback_off_peak_price: float = 0.15

    # --- what the site pays beyond energy supply (see tariffs.py) ---
    site_rate: Optional[str] = None                    # "7", "27", "30", "35", "EV-L"; None -> by customer_class
    include_delivery: bool = True                      # add delivery $/kWh to the energy price
    prorate_fixed_charges: bool = True                 # scale monthly charges for partial months

    # --- what drivers pay at the hub ---
    # None: drivers pay the site's utility price (supply + delivery), e.g. home charging.
    # A number: flat $/kWh posted price (work fee, public price).
    driver_price_per_kwh: Optional[float] = None

    def __post_init__(self) -> None:
        if self.step_minutes <= 0 or 60 % self.step_minutes:
            raise ValueError("step_minutes must be a positive divisor of 60")
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if self.num_chargers < 1:
            raise ValueError("num_chargers must be >= 1")
        if self.battery_kwh is None:
            object.__setattr__(self, "battery_kwh", self.vehicle.battery_kwh)
        if self.kwh_per_mile is None:
            object.__setattr__(self, "kwh_per_mile", self.vehicle.kwh_per_mile)
        if self.site_rate is None and self.customer_class in DEFAULT_SITE_RATE:
            object.__setattr__(self, "site_rate", DEFAULT_SITE_RATE[self.customer_class])
        if self.battery_kwh <= 0:
            raise ValueError("battery_kwh must be positive")
        if self.kwh_per_mile <= 0:
            raise ValueError("kwh_per_mile must be positive")
        if self.charger_type not in CHARGER_TYPES:
            raise ValueError(f"charger_type must be one of {CHARGER_TYPES}")
        if self.driver_price_per_kwh is not None and self.driver_price_per_kwh < 0:
            raise ValueError("driver_price_per_kwh must be >= 0")
        if not 0 < self.charging_efficiency <= 1:
            raise ValueError("charging_efficiency must be in (0, 1]")
        if self.customer_class not in CUSTOMER_CLASSES:
            raise ValueError(f"customer_class must be one of {CUSTOMER_CLASSES}")
        if self.hub_location not in HUB_LOCATIONS:
            raise ValueError(f"hub_location must be one of {HUB_LOCATIONS}")
        if self.move_window_minutes is not None and self.move_window_minutes < 0:
            raise ValueError("move_window_minutes must be >= 0 or None")
        if not set(self.move_rule_at) <= set(HUB_LOCATIONS):
            raise ValueError(f"move_rule_at entries must be in {HUB_LOCATIONS}")


# ====================================================================== home + work
# Settings for CommuteSimulation (ev_charging/commute.py): every driver has their
# own home charger (or none) and shares the chargers at work.

@dataclass(frozen=True)
class WorkHubConfig:
    """The shared chargers at work."""
    num_chargers: int = 2
    charger_kw: float = 7.2
    charger_type: str = "AC"
    customer_class: str = "small_commercial"       # energy supply price class
    site_rate: Optional[str] = None                # None -> DEFAULT_SITE_RATE (Rate 27)
    p_max_kw: Optional[float] = None               # site grid limit (kW); None = no cap
    # Network + maintenance, $/year per charger, paid by the hub (drivers pay the flat fee,
    # not a share of this). None -> $850 for AC ($1,700 per 2 ports), 0 for DC.
    fixed_cost_per_charger_year: Optional[float] = None
    # What drivers pay at work. A flat fee between home and public prices
    # (decided Nov 2026: $0.25/kWh). None = pass-through of the site's price.
    driver_price_per_kwh: Optional[float] = 0.25
    # Most hours a car may stay plugged in at work per day (plugged-in time counts,
    # charging or not). None = no limit.
    daily_limit_hours: Optional[float] = 4.0
    # Move-your-car rule: once a car stops charging, the driver has this many
    # minutes to unplug it. The car then parks and can't plug back in that day.
    move_window_minutes: Optional[int] = 60

    def __post_init__(self) -> None:
        if self.num_chargers < 0:
            raise ValueError("num_chargers must be >= 0")
        if self.charger_type not in CHARGER_TYPES:
            raise ValueError(f"charger_type must be one of {CHARGER_TYPES}")
        if self.customer_class not in CUSTOMER_CLASSES:
            raise ValueError(f"customer_class must be one of {CUSTOMER_CLASSES}")
        if self.site_rate is None:
            object.__setattr__(self, "site_rate", DEFAULT_SITE_RATE[self.customer_class])
        if self.driver_price_per_kwh is not None and self.driver_price_per_kwh < 0:
            raise ValueError("driver_price_per_kwh must be >= 0")
        if self.daily_limit_hours is not None and self.daily_limit_hours < 0:
            raise ValueError("daily_limit_hours must be >= 0 or None")
        if self.move_window_minutes is not None and self.move_window_minutes < 0:
            raise ValueError("move_window_minutes must be >= 0 or None")
        if self.p_max_kw is not None and self.p_max_kw <= 0:
            raise ValueError("p_max_kw must be > 0 or None")
        if self.fixed_cost_per_charger_year is None:
            object.__setattr__(self, "fixed_cost_per_charger_year",
                               850.0 if self.charger_type == "AC" else 0.0)
        if self.fixed_cost_per_charger_year < 0:
            raise ValueError("fixed_cost_per_charger_year must be >= 0")


@dataclass(frozen=True)
class HomeChargingConfig:
    """Each driver's own home charger, billed on the household's meter."""
    customer_class: str = "residential"
    site_rate: Optional[str] = None                # None -> Rate 7 (residential time-of-day)
    # "variable": daily on-peak / monthly off-peak supply prices from the CSV.
    # "fixed_tou": one on/off-peak pair held for each 6-month block (Jan-Jun, Jul-Dec).
    price_mode: str = "variable"
    charger_kw: tuple[tuple[str, float], ...] = tuple(HOME_CHARGER_KW.items())
    # Share of EV drivers with no home charger (renters, street parking).
    # 10%: NREL's 2030 National Charging Network study (Wood et al. 2023) assumes 90% of
    # EVs have reliable overnight home charging (sensitivity runs: 85% and 98%).
    # EV-driver surveys agree: 5.8% without (Plug In America 2025, n~4,500) to 14%
    # (ChargeLab 2024, n=500). Mass-market adoption would push this up: only 33% of
    # all US light-duty vehicles park where home charging exists today (NREL, Ge et al. 2021).
    region: str = "national"
    no_home_share: Optional[float] = None    # was 0.10; None -> NO_HOME_SHARE[region]
    # Network + maintenance for a home L2 charger, $/year: $1,700 per 2-port L2 = $850 per port.
    # Billed to the owner as a flat daily surcharge (this / 365 per day), whether or not
    # they charge that day. L1 has none.
    l2_fixed_cost_per_year: float = 850.0

    def __post_init__(self) -> None:
        if self.customer_class not in CUSTOMER_CLASSES:
            raise ValueError(f"customer_class must be one of {CUSTOMER_CLASSES}")
        if self.site_rate is None:
            object.__setattr__(self, "site_rate", DEFAULT_SITE_RATE[self.customer_class])
        if self.no_home_share is None:
            if self.region not in NO_HOME_SHARE:
                raise ValueError(f"region must be one of {sorted(NO_HOME_SHARE)}")
            object.__setattr__(self, "no_home_share", NO_HOME_SHARE[self.region])
        if not 0 <= self.no_home_share <= 1:
            raise ValueError("no_home_share must be in [0, 1]")
        if self.l2_fixed_cost_per_year < 0:
            raise ValueError("l2_fixed_cost_per_year must be >= 0")
        if self.price_mode not in PRICE_MODES:
            raise ValueError(f"price_mode must be one of {PRICE_MODES}")

    def kw(self, charger_type: str) -> float:
        return dict(self.charger_kw)[charger_type]
    
    def fixed_cost_per_day(self, charger_type: str) -> float:
        return self.l2_fixed_cost_per_year / 365 if charger_type == "L2" else 0.0

    @property
    def shares(self) -> dict[str, float]:
        """Share of drivers per home charger type (L2 / L1 / none)."""
        has = 1 - self.no_home_share
        return {"L2": HOME_CHARGER_MIX["L2"] * has, "L1": HOME_CHARGER_MIX["L1"] * has,
                "none": self.no_home_share}


# Typical public charging prices, $/kWh, are in dataset/charger_prices_summary.csv.
PUBLIC_KINDS = ("L2", "DCFC")


@dataclass(frozen=True)
class PublicStationConfig:
    """A public charging station drivers can detour to from home, or stop at on the
    way home from work.

    Drivers pay the posted price (None -> the dataset's typical price for its kind:
    L2 $0.39, DC fast $0.485). The station pays its own utility bill: Rate 27 for a
    Level 2 lot, Rate EV-L (the EV charging station rate) for DC fast.
    Detours are Boston medians (A7): from home to the nearest public site of that
    kind, and the extra driving for a stop on the way home from work.
    """
    name: str = "public-l2"
    kind: str = "L2"                           # "L2" or "DCFC"
    num_chargers: int = 4                      # median ports per Boston-area site (AFDC)
    charger_kw: float = 7.2
    # Detours (road miles / minutes), from Boston: AFDC public stations around Boston and
    # homes spread over Boston's neighborhoods (scripts/build_boston_stations.py).
    detour_minutes: int = 2                    # one way, from home to the nearest public L2 site
    detour_miles: float = 0.34
    way_home_extra_minutes: int = 1            # extra for a stop on the way home from work
    way_home_extra_miles: float = 0.2
    # Longest stay. Public L2: 4 h (84% of Palo Alto public L2 sessions end within 4 h;
    # median 2.3 h). DC fast: 45 min.
    max_dwell_minutes: int = 240
    driver_price_per_kwh: Optional[float] = None
    customer_class: Optional[str] = None       # None -> small_commercial (L2) / large_commercial (DCFC)
    site_rate: Optional[str] = None            # None -> "27" (L2) / "EV-L" (DCFC)
    p_max_kw: Optional[float] = None           # site grid limit (kW); None = no cap
    # Network + maintenance, $/year per charger, paid by the station (not drivers).
    # None -> $850 for L2 ($1,700 per 2 ports), 0 for DC fast (no figure yet).
    fixed_cost_per_charger_year: Optional[float] = None

    def __post_init__(self) -> None:
        if self.kind not in PUBLIC_KINDS:
            raise ValueError(f"kind must be one of {PUBLIC_KINDS}")
        if self.num_chargers < 1:
            raise ValueError("num_chargers must be >= 1")
        if self.detour_minutes <= 0 or self.detour_miles < 0:
            raise ValueError("detour_minutes must be > 0 and detour_miles >= 0")
        if self.way_home_extra_minutes < 0 or self.way_home_extra_miles < 0:
            raise ValueError("way_home_extra_minutes and way_home_extra_miles must be >= 0")
        if self.max_dwell_minutes <= 0:
            raise ValueError("max_dwell_minutes must be > 0")
        if self.customer_class is None:
            object.__setattr__(self, "customer_class",
                               "small_commercial" if self.kind == "L2" else "large_commercial")
        if self.customer_class not in CUSTOMER_CLASSES:
            raise ValueError(f"customer_class must be one of {CUSTOMER_CLASSES}")
        if self.site_rate is None:
            object.__setattr__(self, "site_rate", "27" if self.kind == "L2" else "EV-L")
        if self.p_max_kw is not None and self.p_max_kw <= 0:
            raise ValueError("p_max_kw must be > 0 or None")
        if self.fixed_cost_per_charger_year is None:
            object.__setattr__(self, "fixed_cost_per_charger_year", 850.0 if self.kind == "L2" else 0.0)
        if self.fixed_cost_per_charger_year < 0:
            raise ValueError("fixed_cost_per_charger_year must be >= 0")

    @property
    def charger_type(self) -> str:
        return "AC" if self.kind == "L2" else "DC"


def default_public_stations() -> tuple[PublicStationConfig, ...]:
    return (
        PublicStationConfig(),
        PublicStationConfig(name="public-dcfc", kind="DCFC", num_chargers=4, charger_kw=150.0,
                            detour_minutes=6, detour_miles=1.06, max_dwell_minutes=45),
    )


@dataclass(frozen=True)
class CommuteConfig:
    # --- time ---
    start: datetime = datetime(2025, 7, 7, 0, 0)      # a Monday
    end: datetime = datetime(2025, 7, 14, 0, 0)
    step_minutes: int = 15

    # --- sites ---
    work: WorkHubConfig = field(default_factory=WorkHubConfig)
    home: HomeChargingConfig = field(default_factory=HomeChargingConfig)
    public: tuple[PublicStationConfig, ...] = field(default_factory=default_public_stations)
    # Drivers only head out to a public station between these hours (start, end).
    public_visit_hours: tuple[int, int] = (6, 22)

    # --- vehicles (all identical: Honda Prologue) ---
    vehicle: VehicleSpec = field(default_factory=default_vehicle)
    charging_efficiency: float = 1.0

    # --- charge goal (A8): always keep enough for the driving ahead plus this
    # buffer, i.e. the battery should never drop below soc_buffer ---
    soc_buffer: float = 0.20

    # --- value of time (A7): $ per hour of the driver's time on a public charging
    # trip (driving there and back, waiting, charging). Every strategy uses the same
    # value: greedy and the centralized controller add it to a trip's cost, and it is
    # in the MARL agents' reward. 0 = drivers only care about money (the default, so
    # earlier results stay comparable). Suggested: 19.40, USDOT's value of personal
    # travel time (Benefit-Cost Analysis Guidance 2025, Table A-2, 2023 dollars).
    value_of_time: float = 0.0

    # --- pricing ---
    price_csv: Optional[Path] = EVERSOURCE_CSV
    peak: PeakWindow = field(default_factory=PeakWindow)
    include_delivery: bool = True
    prorate_fixed_charges: bool = True
    fallback_on_peak_price: float = 0.35              # used only when price_csv is None
    fallback_off_peak_price: float = 0.15
    # Classes whose on-peak hours differ from `peak`: large C&I and Last Resort follow the
    # large C&I time-of-use window (LARGE_CI_PEAK, shifted an hour in daylight time).
    peak_overrides: tuple[tuple[str, PeakWindow], ...] = (
        ("large_commercial", LARGE_CI_PEAK), ("last_resort", LARGE_CI_PEAK))
    # Holidays (New Year's, Memorial Day, July 4, Labor Day, Thanksgiving, Christmas). The
    # tariffs give holidays no special hours, so they keep the weekday on-peak window.
    # holiday_prices (team decision Nov 30): "posted" = the price Eversource posted for the
    # holiday, and the last weekday's on-peak price only when the CSV has no row for it
    # (e.g. July 4 and Labor Day 2025); "previous_day" = always the last weekday's.
    holidays: tuple[date, ...] = field(default_factory=lambda: standard_holidays(range(2024, 2028)))
    holiday_prices: str = "posted"

    def peak_for(self, customer_class: str) -> PeakWindow:
        return dict(self.peak_overrides).get(customer_class, self.peak)

    def __post_init__(self) -> None:
        if self.step_minutes <= 0 or 60 % self.step_minutes:
            raise ValueError("step_minutes must be a positive divisor of 60")
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if not 0 <= self.soc_buffer < 1:
            raise ValueError("soc_buffer must be in [0, 1)")
        if not 0 < self.charging_efficiency <= 1:
            raise ValueError("charging_efficiency must be in (0, 1]")
        if self.value_of_time < 0:
            raise ValueError("value_of_time must be >= 0")
        a, b = self.public_visit_hours
        if not 0 <= a < b <= 24:
            raise ValueError("public_visit_hours must be (start, end) with 0 <= start < end <= 24")
        names = [p.name for p in self.public]
        if len(set(names)) != len(names) or "work" in names:
            raise ValueError("public station names must be unique and not 'work'")
        if not {c for c, _ in self.peak_overrides} <= set(CUSTOMER_CLASSES):
            raise ValueError(f"peak_overrides keys must be in {CUSTOMER_CLASSES}")
        if self.holiday_prices not in HOLIDAY_PRICE_RULES:
            raise ValueError(f"holiday_prices must be one of {HOLIDAY_PRICE_RULES}")


def assign_home_chargers(n: int, shares: dict[str, float]) -> list[str]:
    """Split n drivers into home charger types matching `shares` as closely as
    possible (largest remainder), spread out so the types alternate."""
    raw = {k: n * v for k, v in shares.items()}
    counts = {k: int(v) for k, v in raw.items()}
    for k in sorted(raw, key=lambda k: raw[k] - counts[k], reverse=True)[: n - sum(counts.values())]:
        counts[k] += 1
    out: list[str] = []
    while len(out) < n:   # round-robin: L2, L1, none, L2, ...
        for k in HOME_CHARGER_TYPES:
            if counts.get(k, 0) > 0:
                out.append(k)
                counts[k] -= 1
    return out
