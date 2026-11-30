"""MARL agents: several training seeds, and how much the results depend on a setting.

Trains independent agents (train_marl.py's scenario and options) once per training
seed, tests each on the held-out weeks, and reports the average and spread. With
--vary it repeats that for other values of a setting, one setting at a time, the
rest at their defaults. Settings are train_marl.py options, e.g. the reward sizes
(goal_credit, buffer_penalty, energy_margin), learner settings (explore_scale,
learning_rate, n_steps, gamma, ent_coef), train_days or value_of_time.
Results: sweep.csv in a new run folder; notes in team_notes/MARL_Agent_Plan.md.

    python scripts/sweep_marl.py --seeds 0,1,2                       # bandit, 3 training seeds
    python scripts/sweep_marl.py --seeds 0,1,2 --vary goal_credit=0.25,1 --vary buffer_penalty=0.5,2 --vary energy_margin=0,0.05
    python scripts/sweep_marl.py --learner ppo --seeds 0,1,2 --jobs 2
    python scripts/sweep_marl.py --learner ppo --vary train_days=4000 --vary n_steps=512 --jobs 2
    python scripts/sweep_marl.py --seeds 0,1,2 --sample-drivers --seed 3 --evs 12 --chargers 1 --no-home-share 0.3

Everything after the sweep's own options (--seeds, --vary, --jobs) is passed to train_marl.py.
"""
from __future__ import annotations

import argparse
import copy
import csv
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_greedy as rg  # noqa: E402
import train_marl as tm  # noqa: E402
from ev_charging.marl.env import ChargingEnv  # noqa: E402
from ev_charging.marl.observation import Observer  # noqa: E402
from ev_charging.marl.reward import RewardConfig  # noqa: E402
from ev_charging.marl.training import make_learners, marl_strategy, simulate, summarize, train  # noqa: E402
from ev_charging.run_output import run_folder  # noqa: E402

METRICS = ["per_kwh", "on_peak_share", "public_kwh", "wait_h", "missed", "driver_runs", "end_soc"]
FIELDS = ["setting", "value", "train_seed", *METRICS, "seconds"]


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)     # so --seed (the driver sample) isn't read as --seeds
    ap.add_argument("--seeds", default="0,1,2", help="comma list of training seeds")
    ap.add_argument("--vary", action="append", default=[], metavar="SETTING=V1,V2",
                    help="also try these values of a train_marl.py setting (repeatable)")
    ap.add_argument("--jobs", type=int, default=1, help="training runs at the same time")
    return ap


def one_run(job):
    """Train one set of agents and test it. Returns the row for sweep.csv."""
    a, setting, value, seed = job
    a = copy.copy(a)
    if setting != "default":
        setattr(a, setting, value)
    a.train_seed = seed
    t0 = time.time()
    a.start, a.days = a.train_from, a.episode_days
    drivers = rg.drivers_for(a, rg.build_config(a))
    scenario, test_starts = tm.build_scenarios(a, drivers)
    margin = None if a.energy_margin is not None and a.energy_margin < 0 else a.energy_margin
    reward = RewardConfig(buffer_penalty=a.buffer_penalty, goal_credit=a.goal_credit, energy_margin=margin)
    observer = Observer()
    learners = make_learners(a.learner, scenario.agent_ids, seed=seed, **tm.learner_settings(a))
    train(ChargingEnv(scenario, reward=reward, observer=observer), learners, a.train_days, seed=seed)
    s = summarize([simulate(scenario, lambda sim: marl_strategy(learners, observer, a.learner), start, soc=a.soc)
                   for start in test_starts])
    return {"setting": setting, "value": value, "train_seed": seed,
            **{k: round(s[k], 4) for k in METRICS}, "seconds": round(time.time() - t0)}


def parse_vary(items, a) -> list[tuple[str, object]]:
    out = []
    for item in items:
        name, _, values = item.partition("=")
        name = name.strip().replace("-", "_")
        if not hasattr(a, name) or not values:
            raise SystemExit(f"--vary {item!r}: use SETTING=V1,V2 with a train_marl.py option name")
        for v in values.split(","):
            number = float(v)
            out.append((name, int(number) if name in ("n_steps", "evs", "chargers") else number))
    return out


def main() -> None:
    ap = build_parser()
    own, rest = ap.parse_known_args()
    train_ap = tm.build_parser()
    a = train_ap.parse_args(rest)
    if a.train_days is None:
        a.train_days = tm.DEFAULT_TRAIN_DAYS[a.learner]
    a.seeds, a.vary = own.seeds, ";".join(own.vary)
    seeds = [int(s) for s in own.seeds.split(",") if s.strip()]
    settings = [("default", "")] + parse_vary(own.vary, a)
    jobs = [(a, name, value, seed) for name, value in settings for seed in seeds]
    for extra in ("seeds", "vary"):
        train_ap.add_argument(f"--{extra}", default=None)
    with run_folder(a, train_ap, f"sweep-marl-{a.learner}", always=("evs", "chargers", "train_days", "seeds"),
                    skip=("learner",)) as folder:
        a.start, a.days = a.train_from, a.episode_days
        drivers = rg.drivers_for(a, rg.build_config(a))
        scenario, test_starts = tm.build_scenarios(a, drivers)
        print(f"{a.learner}: {len(settings)} settings x {len(seeds)} training seeds = {len(jobs)} runs of "
              f"{a.train_days:g} simulated days; {len(drivers)} drivers, {a.chargers} work chargers; "
              f"tested on {len(test_starts)} held-out weeks\n")
        for name in [n for n in rg.strategy_names(a.compare) if n != "marl"]:
            s = summarize([simulate(scenario, lambda sim, n=name: rg.STRATEGIES[n](a, sim), start, soc=a.soc)
                           for start in test_starts])
            print(f"  baseline {name:8} ${s['per_kwh']:.3f}/kWh, public {s['public_kwh']:.0f} kWh, "
                  f"waiting {s['wait_h']:.0f} h, missed {s['missed']}/{s['driver_runs']}")
        print()
        rows = []
        with open(folder / "sweep.csv", "w", newline="") as f:
            out = csv.DictWriter(f, fieldnames=FIELDS)
            out.writeheader()
            if own.jobs > 1:
                with ProcessPoolExecutor(max_workers=own.jobs) as pool:
                    results = pool.map(one_run, jobs)
                    for row in results:
                        rows.append(row); out.writerow(row); f.flush()
            else:
                for job in jobs:
                    row = one_run(job)
                    rows.append(row); out.writerow(row); f.flush()
        print(f"  {'setting':28} {'runs':>4} {'$/kWh mean':>10} {'spread':>7} {'min':>6} {'max':>6} "
              f"{'on-peak':>8} {'public kWh':>10} {'waiting h':>9} {'missed goal':>11}")
        for name, value in settings:
            mine = [r for r in rows if r["setting"] == name and r["value"] == value]
            prices = [r["per_kwh"] for r in mine]
            mean = lambda k: statistics.mean(r[k] for r in mine)
            spread = statistics.stdev(prices) if len(prices) > 1 else 0.0
            label = "default" if name == "default" else f"{name} = {value:g}"
            print(f"  {label:28} {len(mine):4d} {statistics.mean(prices):10.3f} {spread:7.3f} {min(prices):6.3f} "
                  f"{max(prices):6.3f} {mean('on_peak_share'):8.0%} {mean('public_kwh'):10.1f} {mean('wait_h'):9.1f} "
                  f"{sum(r['missed'] for r in mine):>6}/{sum(r['driver_runs'] for r in mine):<4}")
        print("  spread = standard deviation of $/kWh across training seeds; other columns are averages, "
              "missed goals are totals.")
        print(f"\nSaved {folder / 'sweep.csv'}")


if __name__ == "__main__":
    main()
