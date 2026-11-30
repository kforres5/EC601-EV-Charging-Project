"""Compare charging strategies: commuting drivers who charge at home, at work, and
at public stations.

Each driver has a home charger (Level 2, Level 1 or none; 10% have none, from
NREL) and shares the work hub. Home: Eversource CT residential supply + Rate 7
delivery, paid by the household. Work: flat $0.25/kWh fee, 4 h/day limit,
move-your-car rule; the hub pays small C&I supply + Rate 27. Public: a Level 2
lot ($0.39/kWh) and a DC fast station ($0.485/kWh), prices from
dataset/charger_prices_summary.csv; each pays its own bill (Rate 27 / Rate EV-L).
Every strategy runs on the same drivers and prices (--strategy, comma list):
  - always: uncontrolled reference: plug in whenever possible, charge at full
    power to --target; if home can't cover tomorrow, fill up at the fastest station
  - greedy: the simplest baseline: each driver buys the cheapest home/work slots
    that keep the battery above the buffer (next driving + 20%), replanning when
    blocked; books the cheapest public station that fits when home + work fall short
  - central: one controller plans every car together (MILP, scipy / HiGHS); same
    posted prices as greedy, plus coordination (team_notes/Centralized_Controller_Plan.md)
  - marl: independent learning agents, one per car, trained by train_marl.py
    (--marl-checkpoint; the drivers then come from the checkpoint, team_notes/MARL_Agent_Plan.md)

    python run_greedy.py                               # 10 drivers, 3 work chargers, 1 week of July 2025
    python run_greedy.py --start 2026-01-05            # winter: work fee cheaper than home off-peak
    python run_greedy.py --sample-drivers --evs 10 --chargers 3 --seed 3
    python run_greedy.py --home-types none,none,L1,L2 # pick each driver's home charger
    python run_greedy.py --no-home-share 0.4 --chargers 2   # more renters, fewer work chargers
    python run_greedy.py --no-public                   # home + work only
    python run_greedy.py --plot                        # dashboards in the run folder
    python run_greedy.py --animate --anim-days 2       # animated GIF of the first 2 days, per strategy
    python run_greedy.py --strategy always,greedy,central   # add the centralized controller
    python run_greedy.py --strategy greedy,central --start 2026-01-05 --chargers 2 --no-home-share 0.3
    python run_greedy.py --strategy greedy,marl --marl-checkpoint outputs/run12_train-lints_.../checkpoint

Each run gets its own folder: outputs/runX_[parameters]/ with summary.txt, params.json and
any charts, e.g. outputs/run4_always-vs-greedy_evs-10_chargers-3_days-7_start-2025-07-07/
(see ev_charging/run_output.py).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from ev_charging.commute import CommuteResult, CommuteSimulation
from ev_charging.config import (HOME_CHARGER_TYPES, CommuteConfig, HomeChargingConfig, WorkHubConfig,
                                assign_home_chargers, default_public_stations)
from ev_charging.ev import EV
from ev_charging.nhts import NEW_ENGLAND, sample_driver_profiles
from ev_charging.paths import REPO_ROOT
from ev_charging.run_output import run_folder
from ev_charging.strategies import AlwaysCharge, Greedy
from ev_charging.tariffs import load_public_prices

def _central(a, sim):
    from ev_charging.central_controller import CentralController
    from ev_charging.strategies.centralized import CentralizedStrategy
    controller = CentralController(sim.fleet_view(), horizon_hours=a.horizon,
                                   time_limit=a.solver_time_limit, public=a.central_public,
                                   objective=a.central_objective,
                                   home_visits=getattr(a, "central_home_visits", False))
    return CentralizedStrategy(controller)


def _marl(a, sim):
    from ev_charging.marl.training import marl_strategy
    learners, meta = load_marl(a)
    return marl_strategy(learners, meta["observer"], meta["learner"])


def load_marl(a):
    """The trained agents from --marl-checkpoint (loaded once per run)."""
    if getattr(a, "_marl", None) is None:
        if not a.marl_checkpoint:
            raise SystemExit("--strategy marl needs --marl-checkpoint <folder made by train_marl.py>")
        from ev_charging.marl.training import load_checkpoint
        try:
            a._marl = load_checkpoint(a.marl_checkpoint)
        except (FileNotFoundError, ValueError, ImportError) as exc:
            raise SystemExit(f"--marl-checkpoint: {exc}")
    return a._marl


# name -> factory(args, sim) returning the strategy every car in that run shares
STRATEGIES = {"always": lambda a, sim: AlwaysCharge(),
              "greedy": lambda a, sim: Greedy(horizon_hours=a.horizon, tie_break=a.tie_break),
              "central": _central, "marl": _marl}
ALIASES = {"both": "always,greedy", "all": "always,greedy,central"}


def strategy_names(text: str) -> list[str]:
    names = [x.strip() for x in ALIASES.get(text, text).split(",") if x.strip()]
    bad = [x for x in names if x not in STRATEGIES]
    if bad or not names:
        raise SystemExit(f"--strategy: unknown {bad}; use a comma list of {list(STRATEGIES)} "
                         f"or one of {list(ALIASES)}")
    return list(dict.fromkeys(names))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--start", default="2025-07-07", help="start date (YYYY-MM-DD), 00:00")
    add_scenario_options(ap)
    ap.add_argument("--strategy", default="always,greedy",
                    help="comma list of always, greedy, central, marl (or 'both' = always,greedy; "
                         "'all' = always,greedy,central)")
    ap.add_argument("--marl-checkpoint", type=Path, default=None,
                    help="marl: folder with trained agents (train_marl.py prints it); the run then "
                         "uses the checkpoint's drivers")
    ap.add_argument("--plot", action="store_true", help="save a dashboard PNG per strategy")
    ap.add_argument("--animate", action="store_true", help="save an animated GIF per strategy")
    ap.add_argument("--anim-days", type=float, default=None,
                    help="animate only the first N days (default: the whole run)")
    ap.add_argument("--every", type=int, default=0,
                    help="animate every Nth timestep (0 = pick one that keeps it under a minute)")
    ap.add_argument("--show", action="store_true", help="open the dashboards in windows")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "outputs",
                    help="where run folders go (each run: <out>/runX_[parameters]/)")
    return ap


def add_scenario_options(ap: argparse.ArgumentParser) -> None:
    """Who drives and where they can charge. Shared with train_marl.py."""
    ap.add_argument("--evs", type=int, default=10)
    ap.add_argument("--chargers", type=int, default=3, help="work hub chargers")
    ap.add_argument("--soc", type=float, default=0.5, help="starting state of charge (0-1)")
    ap.add_argument("--target", type=float, default=0.8,
                    help="most a driver charges to (0-1); always-charge charges up to it")
    ap.add_argument("--buffer", type=float, default=0.2, help="charge goal: never below this SOC")
    ap.add_argument("--value-of-time", type=float, default=0.0,
                    help="$/hour of driver time on public charging trips, used by every strategy "
                         "(0 = money only; USDOT's value of personal travel time is 19.40)")
    ap.add_argument("--work-price", type=float, default=0.25, help="flat $/kWh at work")
    ap.add_argument("--work-limit", type=float, default=4.0,
                    help="hours per day a car may be plugged in at work; -1 = no limit")
    ap.add_argument("--move-window", type=int, default=60,
                    help="minutes to unplug after charging stops at work; -1 = rule off")
    ap.add_argument("--work-kw", type=float, default=7.2)
    ap.add_argument("--no-home-share", type=float, default=0.1,
                    help="share of drivers without a home charger (NREL 2030 study: 10%%)")
    ap.add_argument("--home-types", default=None,
                    help="comma list of L2/L1/none per driver (overrides the mix)")
    ap.add_argument("--no-public", action="store_true", help="no public stations")
    ap.add_argument("--public-l2", type=int, default=4,
                    help="chargers at the public L2 lot (0 = none; 4 = median Boston-area site)")
    ap.add_argument("--public-dcfc", type=int, default=4,
                    help="chargers at the DC fast station (0 = none; 4 = median Boston-area site)")
    ap.add_argument("--l2-price", type=float, default=None, help="public L2 $/kWh (default: dataset)")
    ap.add_argument("--dcfc-price", type=float, default=None, help="DC fast $/kWh (default: dataset)")
    ap.add_argument("--sample-drivers", action="store_true",
                    help="give each driver a real NHTS 2022 commuter's schedule")
    ap.add_argument("--region", choices=["us", "new-england"], default="us")
    ap.add_argument("--errands", action=argparse.BooleanOptionalAction, default=True,
                    help="drivers also make real NHTS 2022 errands and weekend trips (a different "
                         "random draw per driver and day; --region applies). On by default; "
                         "--no-errands = the plain commute routine")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--horizon", type=float, default=96,
                    help="greedy / central planning horizon (hours); 96 h lets a Friday plan see Monday")
    ap.add_argument("--solver-time-limit", type=float, default=60,
                    help="central: seconds per solve (keeps the best plan found)")
    ap.add_argument("--central-public", choices=["as_needed", "always"], default="as_needed",
                    help="central: offer public stations only to cars that need them (faster) or to all")
    ap.add_argument("--central-home-visits", action="store_true",
                    help="central: also plan separate trips to a station from home (default: only "
                         "stops on the way home from work or a trip)")
    ap.add_argument("--central-objective", choices=["drivers", "system"], default="drivers",
                    help="central: minimize what drivers pay, or the electricity bills of homes and "
                         "sites including the sites' demand charges")
    ap.add_argument("--tie-break", choices=["earliest", "latest"], default="earliest",
                    help="greedy: among equally cheap slots, charge earliest or latest")


def build_config(a) -> CommuteConfig:
    start = datetime.fromisoformat(a.start)
    return CommuteConfig(
        start=start, end=start + timedelta(days=a.days), soc_buffer=a.buffer,
        value_of_time=a.value_of_time,
        work=WorkHubConfig(
            num_chargers=a.chargers, charger_kw=a.work_kw, driver_price_per_kwh=a.work_price,
            daily_limit_hours=None if a.work_limit < 0 else a.work_limit,
            move_window_minutes=None if a.move_window < 0 else a.move_window),
        home=HomeChargingConfig(no_home_share=a.no_home_share),
        public=public_stations(a),
    )


def public_stations(a) -> tuple:
    if a.no_public:
        return ()
    l2, dc = default_public_stations()
    out = []
    if a.public_l2 > 0:
        out.append(replace(l2, num_chargers=a.public_l2, driver_price_per_kwh=a.l2_price))
    if a.public_dcfc > 0:
        out.append(replace(dc, num_chargers=a.public_dcfc, driver_price_per_kwh=a.dcfc_price))
    return tuple(out)


def drivers_for(a, cfg: CommuteConfig):
    if a.home_types:
        types = [t.strip() for t in a.home_types.split(",")]
        bad = set(types) - set(HOME_CHARGER_TYPES)
        if bad:
            raise SystemExit(f"--home-types: unknown {sorted(bad)}; use {HOME_CHARGER_TYPES}")
        a.evs = len(types)
    else:
        types = assign_home_chargers(a.evs, cfg.home.shares)
    if a.sample_drivers:
        region = NEW_ENGLAND if a.region == "new-england" else None
        profiles = sample_driver_profiles(a.evs, seed=a.seed, region=region)
    else:
        from ev_charging.driver import DriverProfile
        profiles = [DriverProfile()] * a.evs
    if getattr(a, "errands", False):
        from ev_charging.errands import errand_models
        models = errand_models(a.evs, seed=a.seed, region="new-england" if a.region == "new-england" else None)
        profiles = [replace(p, errands=m) for p, m in zip(profiles, models)]
    return list(zip(profiles, types))


def run_one(cfg: CommuteConfig, drivers, name: str, a, record: bool) -> CommuteResult:
    sim = CommuteSimulation(cfg, record=record)
    strategy = STRATEGIES[name](a, sim)
    for i, (profile, home) in enumerate(drivers, 1):
        sim.add_driver(EV.from_vehicle(f"ev-{i}", cfg.vehicle, soc=a.soc, required_soc=a.target,
                                       driver=profile, strategy=strategy), home)
    result = sim.run()
    controller = getattr(strategy, "controller", None)
    if controller is not None:
        result.notes = controller.summary() + (
            f"; {strategy.fallback_calls} greedy fallbacks" if strategy.fallback_calls else "")
    return result


def print_setup(cfg: CommuteConfig, drivers, a) -> None:
    v, w = cfg.vehicle, cfg.work
    print(f"{cfg.start:%a %Y-%m-%d} to {cfg.end:%a %Y-%m-%d}, {v.name} "
          f"({v.battery_kwh:g} kWh, {v.kwh_per_mile:g} kWh/mi), start SOC {a.soc:.0%}, "
          f"max {a.target:.0%}, buffer {cfg.soc_buffer:.0%}")
    lim = f"{w.daily_limit_hours:g} h/day" if w.daily_limit_hours is not None else "no daily limit"
    mv = f"move within {w.move_window_minutes} min" if w.move_window_minutes is not None else "no move rule"
    price = f"${w.driver_price_per_kwh:.2f}/kWh flat" if w.driver_price_per_kwh is not None else "pass-through"
    print(f"Work hub: {w.num_chargers} x {w.charger_kw:g} kW {w.charger_type}, drivers pay {price}, "
          f"{lim}, {mv}; site billed on Rate {w.site_rate} ({w.customer_class} supply)")
    print(f"Home: own charger (L2 {cfg.home.kw('L2'):g} kW / L1 {cfg.home.kw('L1'):g} kW / none), "
          f"{cfg.home.customer_class} supply + Rate {cfg.home.site_rate} delivery, pass-through")
    for p in cfg.public:
        price = p.driver_price_per_kwh
        price = f"${price:.3f}" if price is not None else f"${load_public_prices()[p.kind]:.3f} (dataset)"
        print(f"Public {p.name}: {p.num_chargers} x {p.charger_kw:g} kW {p.kind}, drivers pay {price}/kWh, "
              f"{p.detour_minutes} min / {p.detour_miles:g} mi from home, stay up to "
              f"{p.max_dwell_minutes} min; site billed on Rate {p.site_rate} ({p.customer_class} supply)")
    if not cfg.public:
        print("Public stations: none")
    print("Drivers:")
    for i, (d, home) in enumerate(drivers, 1):
        print(f"  ev-{i}: {home:>4} home charger | work {d.work_start:%H:%M}-{d.work_end:%H:%M}, "
              f"{d.commute_miles:g} mi / {d.commute_minutes} min each way "
              f"({2 * d.trip_miles * v.kwh_per_mile:.1f} kWh/workday)")


def print_result(r: CommuteResult) -> None:
    print(f"\n=== {r.strategy} ===")
    print(f"  {'EV':6} {'home':5} {'SOC start>end (min)':20} {'home kWh/$':>13} {'work kWh/$':>13} "
          f"{'public kWh/$':>13} {'visits':>6} {'$/kWh':>6} {'on-peak':>7} {'trips<buf':>9} "
          f"{'short kWh':>9} {'wait h':>6}")
    for e in r.ev_results:
        print(f"  {e.ev_id:6} {e.home_charger:5} "
              f"{f'{e.start_soc:.0%}>{e.final_soc:.0%} ({e.min_soc:.0%})':20} "
              f"{e.home_kwh:6.1f}/{e.home_cost:6.2f} {e.work_kwh:6.1f}/{e.work_cost:6.2f} "
              f"{e.public_kwh:6.1f}/{e.public_cost:6.2f} {e.public_visits:6d} "
              f"{e.avg_price_per_kwh:6.3f} {e.on_peak_kwh / e.energy_kwh if e.energy_kwh else 0:7.0%} "
              f"{e.trips_below_buffer:>4}/{e.trips:<4} {e.shortfall_kwh:9.1f} "
              f"{e.work_waiting_hours + e.public_waiting_hours:6.1f}")
    by_type = defaultdict(list)
    for e in r.ev_results:
        by_type[e.home_charger].append(e)
    print("  By home charger type:")
    for t in HOME_CHARGER_TYPES:
        es = by_type.get(t)
        if not es:
            continue
        kwh = sum(e.energy_kwh for e in es)
        cost = sum(e.energy_cost for e in es)
        work = sum(e.work_kwh for e in es)
        public = sum(e.public_kwh for e in es)
        hours = sum(e.public_hours for e in es)
        visits = sum(e.public_visits for e in es)
        way_home = sum(e.way_home_visits for e in es)
        missed = sum(e.missed_goal for e in es)
        share = lambda x: f"{x / kwh if kwh else 0:.0%}"
        print(f"    {t:>4} ({len(es)}): ${cost:.2f} for {kwh:.1f} kWh "
              f"(${cost / kwh if kwh else 0:.3f}/kWh; {share(work)} at work, {share(public)} public, "
              f"{visits} public visits, {way_home} on the way home, {hours:.1f} h), "
              f"{missed}/{len(es)} missed the goal")
    at = f" at {r.peak_home_at:%a %H:%M}" if r.peak_home_at else ""
    print(f"  Drivers paid ${r.total_cost:.2f} (energy ${r.energy_cost:.2f} + fixed fees "
          f"${r.total_cost - r.energy_cost:.2f}: home L2 charger, public station share). Peak load: all homes {r.peak_home_kw:.1f} kW{at}, "
          f"work hub {r.peak_work_kw:.1f} kW")
    for b in r.work_bills:
        print(f"  Work hub bill {b.month} ({b.hours_covered / 24:.0f} days): {b.energy_kwh:.1f} kWh, "
              f"peak {b.peak_kw:.1f} kW | supply ${b.supply_cost:.2f}, delivery ${b.delivery_cost:.2f}, "
              f"demand ${b.demand_cost:.2f}, customer ${b.customer_cost:.2f} -> ${b.total:.2f}")
    print(f"  Work hub: fees ${r.work_revenue:.2f} - bill + network/maintenance ${r.work_site_cost:.2f} "
          f"= margin ${r.work_margin:.2f}" + (f"; over its {r.config.work.p_max_kw:g} kW grid cap "
          f"{r.work_capped_hours:.1f} h ({r.work_curtailed_kwh:.1f} kWh held back)"
          if r.config.work.p_max_kw is not None else ""))
    for st in r.stations:
        demand = sum(b.demand_cost for b in st.bills)
        tiers = ", ".join(f"EV-L tier {b.tier}" for b in st.bills if b.tier)
        print(f"  Public {st.name}: {st.energy_kwh:.1f} kWh at ${st.price:.3f}, peak {st.peak_kw:.0f} kW, "
              f"chargers in use {st.utilization:.0%} of the time | revenue ${st.revenue:.2f} + fees "
              f"${st.fee_revenue:.2f} - bill + network/maintenance ${st.site_cost:.2f} (demand ${demand:.2f}"
              f"{', ' + tiers if tiers else ''}) = margin ${st.margin:.2f}")


def print_comparison(results: dict[str, CommuteResult]) -> None:
    print("\n=== Comparison (same drivers, same posted prices) ===")
    print(f"  {'strategy':10} {'energy $':>9} {'kWh':>7} {'$/kWh':>7} {'on-peak':>8} {'public kWh':>10} "
          f"{'waiting h':>9} {'missed goal':>11}")
    for name, r in results.items():
        kwh = r.energy_kwh
        on = sum(e.on_peak_kwh for e in r.ev_results)
        print(f"  {name:10} {r.energy_cost:9.2f} {kwh:7.1f} {r.price_per_kwh:7.3f} "
              f"{on / kwh if kwh else 0:8.0%} {sum(e.public_kwh for e in r.ev_results):10.1f} "
              f"{sum(e.work_waiting_hours + e.public_waiting_hours for e in r.ev_results):9.1f} "
              f"{sum(e.missed_goal for e in r.ev_results):>6}/{len(r.ev_results)}")
    print("  Strategies charge different amounts (greedy and central buy only what the goal needs),"
          " so compare $/kWh, waiting and missed goals, not totals.\n  $/kWh is energy only; fixed fees"
          " (home L2 charger, public station share) are the same whatever the strategy and shown per run.")
    print(f"  {'strategy':10} {'site bills':>10} {'work peak kW':>12} {'public trips h':>14} {'time cost':>9}"
          "   (site bills: work hub + public stations; time cost: public trips x value of time)")
    for name, r in results.items():
        print(f"  {name:10} {r.site_bills_total:10.2f} {r.peak_work_kw:12.1f} "
              f"{sum(e.public_hours for e in r.ev_results):14.1f} {r.time_cost:9.2f}")


def main() -> None:
    ap = build_parser()
    a = ap.parse_args()
    label = "-vs-".join(strategy_names(a.strategy))
    with run_folder(a, ap, label, always=("evs", "chargers", "days", "start"),
                    skip=("strategy", "marl_checkpoint")):
        run(a)


def run(a) -> None:
    cfg = build_config(a)
    names = strategy_names(a.strategy)
    if "marl" in names:          # each agent learned its own driver: use the trained drivers
        learners, meta = load_marl(a)
        drivers = meta["drivers"]
        a.evs = len(drivers)
        print(f"MARL agents ({meta['learner']}, trained {meta['trained_days']:g} simulated days) from "
              f"{a.marl_checkpoint}: using its {a.evs} drivers")
    else:
        drivers = drivers_for(a, cfg)
    print_setup(cfg, drivers, a)
    results = {}
    for name in names:
        if name == "central":
            print(f"\n(central: solving the fleet plan, up to {a.solver_time_limit:g} s per solve...)")
        results[name] = run_one(cfg, drivers, name, a, record=a.plot or a.show or a.animate)
        print_result(results[name])
        if getattr(results[name], "notes", None):
            print(f"  {results[name].notes}")
    if len(results) > 1:
        print_comparison(results)
    if a.plot or a.show:
        from ev_charging.viz import plot_commute_dashboard
        for name, r in results.items():
            path = a.run_dir / f"{name}_dashboard.png" if a.plot else None
            plot_commute_dashboard(r, path, interactive=a.show)
            if path:
                print(f"Saved {path}")
    if a.animate:
        from ev_charging.viz import animate_commute
        end = cfg.start + timedelta(days=a.anim_days) if a.anim_days else None
        for name, r in results.items():
            path = a.run_dir / f"{name}_commute.gif"
            print(f"Rendering {name} animation...")
            animate_commute(r, path, end=end, every=a.every)
            print(f"Saved {path}")
    if a.show:
        import matplotlib.pyplot as plt
        plt.show()


if __name__ == "__main__":
    main()
