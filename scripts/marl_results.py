"""MARL vs the baselines on held-out weeks, with the detail a results section needs.

Two steps:

  1. run: re-test trained MARL checkpoints and the baselines on the same held-out
     weeks and drivers, and append one row per (strategy, week) to a CSV, plus the
     work hub's charger use by time of day. Rows already in the CSV are skipped,
     so a long run (the central controller can take minutes per week) can be
     split: run the same command again until it says nothing is left.

     python scripts/marl_results.py run --scenario crowded --sample-drivers --seed 3 --evs 12 \\
         --chargers 1 --no-home-share 0.3 --test-weeks 8 --strategies always,greedy,central \\
         --marl bandit-s0=outputs/run15_.../checkpoint --marl ppo-s0=outputs/run38_.../checkpoint \\
         --rows outputs/marl_results/rows.csv --max-seconds 150

     Scenario options are train_marl.py's (and run_greedy.py's); they must match the
     ones the checkpoints were trained with. Drivers come from the first checkpoint
     (or --drivers-from, to run only baselines on a checkpoint's drivers).

  2. summarize: tables (mean and standard deviation over test weeks) as Markdown,
     and a chart of the work hub's chargers through the day.

     python scripts/marl_results.py summarize --rows outputs/marl_results/rows.csv

Cost to drive (the fair cost comparison). Strategies end the week with different
amounts of energy in the battery (the MARL agents top up to ~80%, greedy and central
buy only what the charge goal needs). So the energy left over (end minus start,
battery side) is valued at a reference price, the central controller's $/kWh in that
scenario, and taken out of both the cost and the kWh:
    cost to drive  = energy cost - p_ref x net stored kWh / efficiency
    kWh to drive   = kWh bought  - net stored kWh / efficiency
    $/kWh to drive = cost to drive / kWh to drive
"""
from __future__ import annotations

import argparse
import csv
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_greedy as rg  # noqa: E402
import train_marl as tm  # noqa: E402
from ev_charging.marl.training import load_checkpoint, marl_strategy, simulate  # noqa: E402
from ev_charging.recorder import EVState  # noqa: E402

ROW_FIELDS = [
    "scenario", "strategy", "week", "drivers", "efficiency",
    "energy_cost", "kwh_bought", "start_kwh", "end_kwh", "driving_kwh", "end_soc",
    "home_kwh", "work_kwh", "public_kwh", "on_peak_kwh", "public_visits", "way_home_visits",
    "public_hours", "work_wait_h", "public_wait_h",
    "missed_driver_weeks", "trips", "trips_below_buffer", "hours_below_buffer", "shortfall_kwh", "min_soc",
    "work_chargers", "work_window_h", "work_charging_h", "work_plugged_idle_h", "work_waiting_car_h",
    "peak_work_kw", "work_site_cost", "public_site_cost", "solver_note",
]
PROFILE_FIELDS = ["scenario", "strategy", "week", "slot", "charging", "plugged_idle", "waiting"]
WORK_WINDOW = (7, 19)          # weekday hours used for the work charger's busy share


def parse_marl(items):
    out = []
    for item in items or []:
        label, _, path = item.partition("=")
        if not path:
            raise SystemExit(f"--marl wants label=checkpoint_folder, got {item!r}")
        out.append((label, Path(path)))
    return out


def week_row(scenario: str, strategy: str, start, result, eff: float) -> tuple[dict, list[dict]]:
    evs = result.ev_results
    cfg = result.config
    batt = cfg.vehicle.battery_kwh
    step_h = cfg.step_minutes / 60
    n_work = cfg.work.num_chargers
    charging = idle = waiting = 0.0
    window_h = 0.0
    profile = defaultdict(lambda: [0.0, 0.0, 0.0, 0])
    for rec in result.timeline[:-1]:
        t = rec.time
        if t.weekday() >= 5:
            continue
        at_work = [s for s in rec.evs if s.location == "work"]
        c = sum(1 for s in at_work if s.state is EVState.CHARGING and s.charger_id is not None)
        i = sum(1 for s in at_work if s.state is EVState.IDLE and s.charger_id is not None)
        w = sum(1 for s in at_work if s.state is EVState.WAITING)
        slot = t.hour * 4 + t.minute // 15
        p = profile[slot]
        p[0] += c
        p[1] += i
        p[2] += w
        p[3] += 1
        if WORK_WINDOW[0] <= t.hour < WORK_WINDOW[1]:
            charging += c * step_h
            idle += i * step_h
            waiting += w * step_h
            window_h += step_h
    row = {
        "scenario": scenario, "strategy": strategy, "week": f"{start:%Y-%m-%d}", "drivers": len(evs),
        "efficiency": eff,
        "energy_cost": sum(e.energy_cost for e in evs), "kwh_bought": sum(e.energy_kwh for e in evs),
        "start_kwh": sum(e.start_soc for e in evs) * batt, "end_kwh": sum(e.final_soc for e in evs) * batt,
        "driving_kwh": sum(e.energy_driven_kwh for e in evs),
        "end_soc": sum(e.final_soc for e in evs) / len(evs),
        "home_kwh": sum(e.home_kwh for e in evs), "work_kwh": sum(e.work_kwh for e in evs),
        "public_kwh": sum(e.public_kwh for e in evs), "on_peak_kwh": sum(e.on_peak_kwh for e in evs),
        "public_visits": sum(e.public_visits for e in evs),
        "way_home_visits": sum(e.way_home_visits for e in evs),
        "public_hours": sum(e.public_hours for e in evs),
        "work_wait_h": sum(e.work_waiting_hours for e in evs),
        "public_wait_h": sum(e.public_waiting_hours for e in evs),
        "missed_driver_weeks": sum(e.missed_goal for e in evs), "trips": sum(e.trips for e in evs),
        "trips_below_buffer": sum(e.trips_below_buffer for e in evs),
        "hours_below_buffer": sum(e.hours_below_buffer for e in evs),
        "shortfall_kwh": sum(e.shortfall_kwh for e in evs), "min_soc": min(e.min_soc for e in evs),
        "work_chargers": n_work, "work_window_h": window_h, "work_charging_h": charging,
        "work_plugged_idle_h": idle, "work_waiting_car_h": waiting,
        "peak_work_kw": result.peak_work_kw, "work_site_cost": result.work_site_cost,
        "public_site_cost": sum(st.site_cost for st in result.stations),
        "solver_note": (result.notes or "").replace("\n", " ")[:300],
    }
    prof = [{"scenario": scenario, "strategy": strategy, "week": row["week"], "slot": s,
             "charging": v[0] / v[3], "plugged_idle": v[1] / v[3], "waiting": v[2] / v[3]}
            for s, v in sorted(profile.items())]
    return row, prof


def done_keys(path: Path) -> set:
    if not path.exists():
        return set()
    with open(path, newline="") as f:
        return {(r["scenario"], r["strategy"], r["week"]) for r in csv.DictReader(f)}


def append(path: Path, fields, rows) -> None:
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        if new:
            w.writeheader()
        for r in rows:
            w.writerow({k: (round(v, 6) if isinstance(v, float) else v) for k, v in r.items()})


def cmd_run(argv) -> None:
    ap = tm.build_parser()
    ap.prog = "marl_results.py run"
    ap.add_argument("--scenario", required=True, help="a name for this scenario in the CSV")
    ap.add_argument("--marl", action="append", help="label=checkpoint folder (repeat)")
    ap.add_argument("--strategies", default="always,greedy,central", help="baselines (comma list)")
    ap.add_argument("--drivers-from", type=Path, default=None,
                    help="checkpoint folder to take the drivers from without testing its agents")
    ap.add_argument("--rows", type=Path, default=tm.REPO_ROOT / "outputs" / "marl_results" / "rows.csv")
    # --max-seconds (from train_marl.py's options): stop starting new runs after that long; rerun to continue
    a = ap.parse_args(argv)
    marl = parse_marl(a.marl)
    loaded = {label: load_checkpoint(path) for label, path in marl}
    if a.drivers_from is not None or loaded:
        meta = load_checkpoint(a.drivers_from)[1] if a.drivers_from is not None else next(iter(loaded.values()))[1]
        drivers = meta["drivers"]
        a.evs = len(drivers)
    else:
        a.start, a.days = a.train_from, a.episode_days
        drivers = rg.drivers_for(a, rg.build_config(a))
    scenario, test_starts = tm.build_scenarios(a, drivers)
    eff = scenario.cfg.charging_efficiency
    strategies = {n: (lambda sim, n=n: rg.STRATEGIES[n](a, sim))
                  for n in rg.strategy_names(a.strategies) if n != "marl"} if a.strategies else {}
    for label, (learners, meta) in loaded.items():
        strategies[label] = (lambda sim, l=learners, m=meta: marl_strategy(l, m["observer"], m["learner"]))
    profile_path = a.rows.with_name(a.rows.stem + "_work_profile.csv")
    have = done_keys(a.rows)
    t0 = time.time()
    left = 0
    for name, factory in strategies.items():
        for start in test_starts:
            key = (a.scenario, name, f"{start:%Y-%m-%d}")
            if key in have:
                continue
            if a.max_seconds is not None and time.time() - t0 > a.max_seconds:
                left += 1
                continue
            t1 = time.time()
            result = simulate(scenario, factory, start, soc=a.soc, record=True)
            row, prof = week_row(a.scenario, name, start, result, eff)
            append(a.rows, ROW_FIELDS, [row])
            append(profile_path, PROFILE_FIELDS, prof)
            print(f"{a.scenario:10} {name:12} {start:%Y-%m-%d}  ${row['energy_cost'] / row['kwh_bought']:.3f}/kWh  "
                  f"missed {row['missed_driver_weeks']}  ({time.time() - t1:.0f} s)", flush=True)
    print(f"{left} runs left" if left else "all runs done")


# ------------------------------------------------------------------ summarize
def _f(r, k):
    return float(r[k])


def _mean_sd(xs):
    n = len(xs)
    m = sum(xs) / n
    sd = (sum((x - m) ** 2 for x in xs) / (n - 1)) ** 0.5 if n > 1 else 0.0
    return m, sd


def cmd_summarize(argv) -> None:
    ap = argparse.ArgumentParser(prog="marl_results.py summarize")
    ap.add_argument("--rows", type=Path, default=tm.REPO_ROOT / "outputs" / "marl_results" / "rows.csv")
    ap.add_argument("--reference", default="central",
                    help="strategy whose $/kWh values leftover energy (default central)")
    ap.add_argument("--chart", type=Path, default=None, help="PNG of the work hub through the day")
    a = ap.parse_args(argv)
    with open(a.rows, newline="") as f:
        rows = list(csv.DictReader(f))
    by = defaultdict(list)
    for r in rows:
        by[(r["scenario"], r["strategy"])].append(r)
    scenarios = list(dict.fromkeys(r["scenario"] for r in rows))
    out = []
    for sc in scenarios:
        names = [s for (x, s) in by if x == sc]
        ref_rows = by.get((sc, a.reference))
        if not ref_rows:
            raise SystemExit(f"{sc}: no {a.reference} rows to set the reference price")
        p_ref = sum(_f(r, "energy_cost") for r in ref_rows) / sum(_f(r, "kwh_bought") for r in ref_rows)
        weeks = sorted({r["week"] for r in ref_rows})
        out.append(f"\n### {sc}  ({len(weeks)} test weeks; leftover energy valued at {a.reference}'s "
                   f"${p_ref:.3f}/kWh)\n")
        out.append("| strategy | $/kWh bought | $/kWh to drive | vs " + a.reference + " (paired weeks)" +
                   " | cost to drive per driver-week | end SOC | missed driver-weeks | trips below buffer "
                   "| hours below buffer | shortfall kWh | lowest SOC |")
        out.append("|---|---|---|---|---|---|---|---|---|---|---|")
        def drive_price(r):
            stored = (_f(r, "end_kwh") - _f(r, "start_kwh")) / _f(r, "efficiency")
            return (_f(r, "energy_cost") - p_ref * stored) / (_f(r, "kwh_bought") - stored)
        ref_by_week = {r["week"]: drive_price(r) for r in ref_rows}
        stats = {}
        for name in names:
            rs = sorted(by[(sc, name)], key=lambda r: r["week"])
            per_week, bought, drive_cost = [], [], []
            for r in rs:
                eff = _f(r, "efficiency")
                stored = (_f(r, "end_kwh") - _f(r, "start_kwh")) / eff
                cost = _f(r, "energy_cost") - p_ref * stored
                kwh = _f(r, "kwh_bought") - stored
                per_week.append(cost / kwh)
                bought.append(_f(r, "energy_cost") / _f(r, "kwh_bought"))
                drive_cost.append(cost / int(r["drivers"]))
            tot_cost = sum(_f(r, "energy_cost") - p_ref * (_f(r, "end_kwh") - _f(r, "start_kwh")) / _f(r, "efficiency") for r in rs)
            tot_kwh = sum(_f(r, "kwh_bought") - (_f(r, "end_kwh") - _f(r, "start_kwh")) / _f(r, "efficiency") for r in rs)
            stats[name] = (rs, per_week, bought, drive_cost, tot_cost / tot_kwh)
        for name, (rs, per_week, bought, drive_cost, overall) in stats.items():
            m_b, sd_b = _mean_sd(bought)
            m_d, sd_d = _mean_sd(per_week)
            m_c, sd_c = _mean_sd(drive_cost)
            gaps = [drive_price(r) / ref_by_week[r["week"]] - 1 for r in rs if r["week"] in ref_by_week]
            m_g, sd_g = _mean_sd(gaps) if gaps else (0.0, 0.0)
            gap = f"{m_g:+.1%} ± {sd_g:.1%}"
            dw = sum(int(r["drivers"]) for r in rs)
            out.append(f"| {name} | {m_b:.3f} ± {sd_b:.3f} | {m_d:.3f} ± {sd_d:.3f} | {gap} | "
                       f"${m_c:.2f} ± {sd_c:.2f} | {sum(_f(r, 'end_soc') for r in rs) / len(rs):.0%} | "
                       f"{sum(int(r['missed_driver_weeks']) for r in rs)}/{dw} | "
                       f"{sum(int(r['trips_below_buffer']) for r in rs)}/{sum(int(r['trips']) for r in rs)} | "
                       f"{sum(_f(r, 'hours_below_buffer') for r in rs):.1f} | "
                       f"{sum(_f(r, 'shortfall_kwh') for r in rs):.1f} | "
                       f"{min(_f(r, 'min_soc') for r in rs):.0%} |")
        out.append("\n| strategy | home / work / public kWh share | on-peak | public visits (on the way home) "
                   "| waiting at work, car-h | waiting at public, car-h | work charger busy | "
                   "charging / plugged idle | work peak kW | site bills (work + public) |")
        out.append("|---|---|---|---|---|---|---|---|---|---|")
        for name, (rs, *_rest) in stats.items():
            kwh = sum(_f(r, "kwh_bought") for r in rs)
            share = lambda k: sum(_f(r, k) for r in rs) / kwh
            cap = sum(_f(r, "work_window_h") * int(r["work_chargers"]) for r in rs)
            ch = sum(_f(r, "work_charging_h") for r in rs)
            idle = sum(_f(r, "work_plugged_idle_h") for r in rs)
            busy = f"{(ch + idle) / cap:.0%}" if cap else "n/a"
            split = f"{ch / (ch + idle):.0%} / {idle / (ch + idle):.0%}" if ch + idle else "n/a"
            out.append(f"| {name} | {share('home_kwh'):.0%} / {share('work_kwh'):.0%} / {share('public_kwh'):.0%} | "
                       f"{share('on_peak_kwh'):.0%} | {sum(int(r['public_visits']) for r in rs)} "
                       f"({sum(int(r['way_home_visits']) for r in rs)}) | "
                       f"{sum(_f(r, 'work_wait_h') for r in rs):.0f} | {sum(_f(r, 'public_wait_h') for r in rs):.0f} | "
                       f"{busy} | {split} | {max(_f(r, 'peak_work_kw') for r in rs):.1f} | "
                       f"${sum(_f(r, 'work_site_cost') + _f(r, 'public_site_cost') for r in rs):,.0f} |")
    print("\n".join(out))
    if a.chart:
        work_chart(a.rows.with_name(a.rows.stem + "_work_profile.csv"), a.chart)


COLORS = {"always": "#9aa0a6", "greedy": "#e8710a", "central": "#1a73e8", "bandit": "#188038", "ppo": "#a142f4"}


def _group(name: str) -> str:
    """bandit-s0, bandit-s1 ... -> bandit (seeds are averaged in the chart)."""
    return name.split("-s")[0] if "-s" in name else name


def work_chart(path: Path, png: Path, show=("greedy", "central", "bandit", "ppo")) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    by = defaultdict(lambda: defaultdict(list))         # (scenario, group) -> slot -> rows
    seeds = defaultdict(set)
    for r in rows:
        g = _group(r["strategy"])
        if g in show:
            by[(r["scenario"], g)][int(r["slot"])].append(r)
            seeds[(r["scenario"], g)].add(r["strategy"])
    scenarios = list(dict.fromkeys(r["scenario"] for r in rows))
    fig, axes = plt.subplots(1, len(scenarios), figsize=(4.2 * len(scenarios), 3.6), squeeze=False, sharey=True)
    for ax, sc in zip(axes[0], scenarios):
        for g in show:
            slots = by.get((sc, g))
            if not slots:
                continue
            xs = [s for s in sorted(slots) if 6 * 4 <= s < 19 * 4]
            mean = lambda k: [sum(float(r[k]) for r in slots[s]) / len(slots[s]) for s in xs]
            hours = [s / 4 for s in xs]
            n = len(seeds[(sc, g)])
            label = f"{g} ({n} seeds)" if n > 1 else g
            ax.plot(hours, mean("charging"), color=COLORS[g], lw=1.6, label=f"{label}: charging")
            ax.plot(hours, mean("waiting"), color=COLORS[g], lw=1.6, ls="--", label=f"{label}: waiting")
        ax.set_title(sc)
        ax.set_xlabel("hour of day (weekdays)")
        ax.grid(alpha=0.3)
    axes[0][0].set_ylabel("cars at the work hub (average)")
    handles, labels = axes[0][-1].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncols=4, fontsize=8, frameon=False)
    fig.suptitle("Work hub: cars charging (solid) and waiting for a charger (dashed)", fontsize=11)
    fig.tight_layout(rect=(0, 0.12, 1, 1))
    fig.savefig(png, dpi=150)
    print(f"Saved {png}")


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("run", "summarize"):
        raise SystemExit("usage: marl_results.py run ... | summarize ...  (see the docstring)")
    {"run": cmd_run, "summarize": cmd_summarize}[sys.argv[1]](sys.argv[2:])


if __name__ == "__main__":
    main()
