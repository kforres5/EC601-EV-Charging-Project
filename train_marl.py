"""Train independent MARL agents (one per car), then test them against the baselines.

Every driver gets its own learning agent. The agents act in the same simulation
(home, work and public charging; run_greedy.py describes the sites), each seeing
only its own public information and learning only from its own reward
(team_notes/MARL_Agent_Plan.md):
  - lints: contextual bandit, linear Thompson sampling. Learns in days; doesn't plan ahead.
  - ppo:   PPO (Stable-Baselines3). Plans ahead; needs far more training
           (pip install stable-baselines3 sb3-contrib).

Training runs one-week episodes that start on random Mondays inside the training
months, with a random starting charge per car. Testing uses weeks from held-out
months (--test-from / --test-to), the same drivers and a fixed starting charge,
and runs the baselines on exactly the same weeks.

    python train_marl.py                                   # bandit, 10 drivers, 200 simulated days
    python train_marl.py --learner ppo                     # PPO, 2000 simulated days (~10-15 min)
    python train_marl.py --sample-drivers --seed 3 --evs 12 --chargers 1 --no-home-share 0.3
    python train_marl.py --compare always,greedy,central   # also test the centralized controller
    python train_marl.py --resume outputs/run12_train-ppo_.../checkpoint --train-days 1000   # keep training

The run folder (outputs/runX_train-<learner>_.../) gets summary.txt, params.json,
training.csv (one row per episode), training_curve.png, evaluation.csv (one row per
test week and strategy) and checkpoint/ (the trained agents). Use the agents in
any other run with:

    python run_greedy.py --strategy greedy,marl --marl-checkpoint <run folder>/checkpoint --plot
"""
from __future__ import annotations

import argparse
import csv
import time as clock
from datetime import datetime, timedelta
from pathlib import Path

import run_greedy as rg
from ev_charging.marl.env import ChargingEnv, Scenario, mondays
from ev_charging.marl.observation import ACTION_NAMES, Observer
from ev_charging.marl.reward import RewardConfig
from ev_charging.marl.training import (LEARNERS, load_checkpoint, make_learners, marl_strategy,
                                       run_episode, save_checkpoint, simulate, summarize)
from ev_charging.paths import REPO_ROOT
from ev_charging.run_output import run_folder

DEFAULT_TRAIN_DAYS = {"lints": 200, "ppo": 2000}
EPISODE_FIELDS = ["episode", "start", "simulated_days", "reward_per_driver_day", "per_kwh", "on_peak_share",
                  "work_kwh", "public_kwh", "wait_h", "missed", "hours_below_buffer", "end_soc",
                  *[f"n_{a}" for a in ACTION_NAMES]]
EVAL_FIELDS = ["strategy", "start", "cost", "kwh", "per_kwh", "on_peak_share", "work_kwh", "public_kwh",
               "public_hours", "wait_h", "missed", "hours_below_buffer", "end_soc"]


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--learner", choices=LEARNERS, default="lints")
    ap.add_argument("--train-days", type=float, default=None,
                    help="simulated days of training (default: 200 for lints, 2000 for ppo)")
    ap.add_argument("--episode-days", type=int, default=7, help="length of one episode")
    ap.add_argument("--train-from", default="2024-10-07", help="first training day (episodes start on Mondays)")
    ap.add_argument("--train-to", default="2026-06-28", help="last training day")
    ap.add_argument("--test-from", default="2026-07-06", help="first test day (held-out months)")
    ap.add_argument("--test-to", default="2026-10-25", help="last test day")
    ap.add_argument("--test-weeks", type=int, default=4,
                    help="test weeks, spread evenly over the test months (0 = every week)")
    ap.add_argument("--test-months", default=None,
                    help="hold out whole months instead of one test period, e.g. "
                         "2025-01,2025-07,2026-01,2026-04,2026-07,2026-10: test weeks lie inside them, "
                         "training weeks (from --train-from to --test-to) never touch them")
    ap.add_argument("--cycle-weeks", action="store_true",
                    help="training goes through every training week (shuffled) before repeating one")
    ap.add_argument("--show-queue", action="store_true",
                    help="ablation: agents see how many other cars wait for a work charger")
    ap.add_argument("--compare", default="always,greedy",
                    help="baselines to run on the test weeks: comma list of always, greedy, central")
    ap.add_argument("--train-soc", default="0.3,0.8",
                    help="training: each car's starting SOC is drawn from low,high (tests use --soc)")
    ap.add_argument("--train-seed", type=int, default=0, help="random seed for learning (--seed picks the drivers)")
    ap.add_argument("--resume", type=Path, default=None,
                    help="checkpoint folder to keep training (its learner and drivers are used)")
    ap.add_argument("--checkpoint-every", type=int, default=25, help="save the agents every N episodes")
    ap.add_argument("--max-seconds", type=float, default=None,
                    help="stop training after this many seconds and save (continue with --resume)")
    ap.add_argument("--total-days", type=float, default=None,
                    help="the whole training run's length when it is split over several --resume runs: "
                         "sets how far along training is (PPO lowers its learning rate and exploration with it)")
    rg.add_scenario_options(ap)
    g = ap.add_argument_group("reward (ev_charging/marl/reward.py)")
    d = RewardConfig()
    g.add_argument("--buffer-penalty", type=float, default=d.buffer_penalty,
                   help="$ per kWh below the buffer, per hour")
    g.add_argument("--goal-credit", type=float, default=d.goal_credit,
                   help="$ per kWh added while short of the goal (buffer + next 24 h of driving)")
    g.add_argument("--energy-margin", type=float, default=d.energy_margin,
                   help="energy added is valued at the driver's reference price + this; -1 = plain money reward")
    g = ap.add_argument_group("learner settings (defaults in ev_charging/marl/lints.py and ppo.py)")
    g.add_argument("--explore-scale", type=float, default=None, help="lints: spread of the Thompson draws ($)")
    g.add_argument("--learning-rate", type=float, default=None, help="ppo")
    g.add_argument("--n-steps", type=int, default=None, help="ppo: decisions between updates")
    g.add_argument("--gamma", type=float, default=None, help="ppo: discount per decision")
    g.add_argument("--ent-coef", type=float, default=None, help="ppo: exploration bonus")
    ap.add_argument("--no-plot", action="store_true", help="skip training_curve.png")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "outputs",
                    help="where run folders go (each run: <out>/runX_[parameters]/)")
    return ap


def learner_settings(a) -> dict:
    names = {"lints": ["explore_scale"], "ppo": ["learning_rate", "n_steps", "gamma", "ent_coef"]}[a.learner]
    return {k: getattr(a, k) for k in names if getattr(a, k) is not None}


def day(text: str) -> datetime:
    return datetime.fromisoformat(text)


def build_scenarios(a, drivers):
    """(training scenario, test weeks). Episodes must end inside their period."""
    a.start, a.days = a.train_from, a.episode_days       # build_config wants a start and length
    cfg = rg.build_config(a)
    span = timedelta(days=a.episode_days)
    if getattr(a, "test_months", None):
        held = {tuple(int(x) for x in m.strip().split("-")) for m in a.test_months.split(",") if m.strip()}
        months = lambda m: {((m + timedelta(days=i)).year, (m + timedelta(days=i)).month)
                            for i in range(a.episode_days)}
        end = day(a.test_to) + timedelta(days=1)
        weeks = [m for m in mondays(day(a.train_from), day(a.test_to)) if m + span <= end]
        test_starts = [m for m in weeks if months(m) <= held]
        train_starts = [m for m in weeks if not months(m) & held]
    else:
        train_starts = [m for m in mondays(day(a.train_from), day(a.train_to)) if m + span <= day(a.train_to) + timedelta(days=1)]
        test_starts = [m for m in mondays(day(a.test_from), day(a.test_to)) if m + span <= day(a.test_to) + timedelta(days=1)]
    if not train_starts or not test_starts:
        raise SystemExit("no whole episode fits in the training or test period; check the dates")
    if a.test_weeks and a.test_weeks < len(test_starts):
        n = len(test_starts)
        picks = sorted({round(i * (n - 1) / max(1, a.test_weeks - 1)) for i in range(a.test_weeks)})
        test_starts = [test_starts[i] for i in picks]
    lo, hi = (float(x) for x in a.train_soc.split(","))
    scenario = Scenario(cfg, drivers, train_starts, episode_days=a.episode_days, target_soc=a.target,
                        soc_range=(lo, hi), cycle_starts=getattr(a, "cycle_weeks", False))
    return scenario, test_starts


def evaluate(a, scenario, strategies: dict, test_starts) -> dict:
    """Run every strategy on every test week. {name: [CommuteResult per week]}."""
    out = {}
    for name, factory in strategies.items():
        out[name] = [simulate(scenario, factory, start, soc=a.soc) for start in test_starts]
    return out


def print_evaluation(results: dict) -> None:
    print(f"  {'strategy':12} {'paid':>9} {'kWh':>8} {'$/kWh':>7} {'on-peak':>8} {'at work':>8} {'public kWh':>10} "
          f"{'waiting h':>9} {'missed goal':>11} {'end SOC':>8}")
    for name, runs in results.items():
        s = summarize(runs)
        print(f"  {name:12} {s['cost']:9.2f} {s['kwh']:8.1f} {s['per_kwh']:7.3f} {s['on_peak_share']:8.0%} "
              f"{s['work_kwh'] / s['kwh'] if s['kwh'] else 0:8.0%} {s['public_kwh']:10.1f} {s['wait_h']:9.1f} "
              f"{s['missed']:>6}/{s['driver_runs']:<4} {s['end_soc']:8.0%}")
    print("  'missed goal' counts driver-weeks that dropped below the buffer. Strategies charge different\n"
          "  amounts (see end SOC), so compare $/kWh, waiting and missed goals, not totals.")


def main() -> None:
    ap = build_parser()
    a = ap.parse_args()
    resumed = None
    if a.resume is not None:
        try:
            resumed = load_checkpoint(a.resume)
        except (FileNotFoundError, ValueError, ImportError) as exc:
            raise SystemExit(f"--resume: {exc}")
        a.learner = resumed[1]["learner"]
    if a.train_days is None:
        a.train_days = DEFAULT_TRAIN_DAYS[a.learner]
    if a.energy_margin is not None and a.energy_margin < 0:
        a.energy_margin = None
    with run_folder(a, ap, f"train-{a.learner}", always=("evs", "chargers", "train_days"),
                    skip=("learner", "resume")) as folder:
        run(a, folder, resumed)


def run(a, folder: Path, resumed) -> None:
    reward = RewardConfig(buffer_penalty=a.buffer_penalty, goal_credit=a.goal_credit,
                          energy_margin=a.energy_margin)       # value of time: --value-of-time (the scenario's)
    if resumed is not None:
        learners, meta = resumed
        drivers, observer, done_days = meta["drivers"], meta["observer"], meta["trained_days"]
        a.evs = len(drivers)
        print(f"Resuming {a.learner} agents from {a.resume} ({done_days:g} simulated days so far)")
    else:
        a.start, a.days = a.train_from, a.episode_days
        drivers = rg.drivers_for(a, rg.build_config(a))
        observer, done_days = Observer(show_queue=a.show_queue), 0.0
        learners = None
    scenario, test_starts = build_scenarios(a, drivers)
    if learners is None:
        learners = make_learners(a.learner, scenario.agent_ids, seed=a.train_seed, **learner_settings(a))
    rg.print_setup(scenario.cfg, drivers, a)
    episodes = max(1, round(a.train_days / a.episode_days))
    print(f"\nLearner: {a.learner}, one independent agent per car ({len(learners)} agents)")
    print(f"Training: {episodes} episodes of {a.episode_days} days = {episodes * a.episode_days} simulated days, "
          f"starting on Mondays from {scenario.starts[0]:%Y-%m-%d} to {scenario.starts[-1]:%Y-%m-%d}; "
          f"starting SOC {scenario.soc_range[0]:.0%}-{scenario.soc_range[1]:.0%}")
    print(f"Reward: value of time ${a.value_of_time:g}/h (drivers without their own), buffer penalty ${reward.buffer_penalty:g}/kWh-hour, "
          f"shortfall ${reward.shortfall_penalty:g}/kWh, goal credit ${reward.goal_credit:g}/kWh, "
          + (f"energy valued at reference price + ${reward.energy_margin:g}/kWh"
             if reward.energy_margin is not None else "plain money (energy not valued)"))
    print(f"Testing: {len(test_starts)} held-out weeks ({', '.join(f'{t:%Y-%m-%d}' for t in test_starts)}), "
          f"starting SOC {a.soc:.0%}\n")

    env = ChargingEnv(scenario, reward=reward, observer=observer)
    env.cycle_seed = a.train_seed
    env.episode_index = round(done_days / a.episode_days)       # resumed: carry on the same order of weeks
    total_planned = a.total_days or (done_days + episodes * a.episode_days)
    checkpoint = folder / "checkpoint"
    rows = []
    t0 = clock.time()
    every = max(1, episodes // 20)
    n_drivers = len(drivers)

    def save(days_done: float) -> None:
        save_checkpoint(checkpoint, learners, scenario, observer, reward, trained_days=days_done,
                        extra={"scenario_options": {k: (str(v) if isinstance(v, Path) else v)
                                                    for k, v in vars(a).items() if not k.startswith("_")
                                                    and k != "run_dir"}})

    with open(folder / "training.csv", "w", newline="") as f:
        out = csv.DictWriter(f, fieldnames=EPISODE_FIELDS)
        out.writeheader()
        print(f"  {'episode':>7} {'sim days':>8} {'reward/driver-day':>17} {'$/kWh':>7} {'on-peak':>8} "
              f"{'public kWh':>10} {'waiting h':>9} {'missed':>6} {'seconds':>7}")
        for i in range(1, episodes + 1):
            if a.max_seconds is not None and clock.time() - t0 > a.max_seconds:
                episodes = i - 1
                print(f"  stopped after {episodes} episodes (--max-seconds {a.max_seconds:g})")
                break
            for learner in learners.values():
                learner.set_progress((done_days + (i - 1) * a.episode_days) / total_planned)
            result, stats = run_episode(env, learners, train=True,
                                        seed=a.train_seed + round(done_days) if i == 1 else None)
            s = summarize([result])
            row = {"episode": i, "start": f"{env.start:%Y-%m-%d}", "simulated_days": done_days + i * a.episode_days,
                   "reward_per_driver_day": round(sum(stats["reward"].values()) / n_drivers / a.episode_days, 4),
                   **{k: round(s[k], 4) for k in ("per_kwh", "on_peak_share", "work_kwh", "public_kwh", "wait_h",
                                                  "hours_below_buffer", "end_soc")},
                   "missed": s["missed"], **{f"n_{n}": int(c) for n, c in zip(ACTION_NAMES, stats["actions"])}}
            rows.append(row)
            out.writerow(row)
            f.flush()
            if i % every == 0 or i == 1 or i == episodes:
                print(f"  {i:7d} {row['simulated_days']:8.0f} {row['reward_per_driver_day']:17.3f} {s['per_kwh']:7.3f} "
                      f"{s['on_peak_share']:8.0%} {s['public_kwh']:10.1f} {s['wait_h']:9.1f} {s['missed']:6d} "
                      f"{clock.time() - t0:7.0f}")
            if i % a.checkpoint_every == 0:
                save(done_days + i * a.episode_days)
    total_days = done_days + episodes * a.episode_days
    save(total_days)
    print(f"\nTrained {total_days:g} simulated days in {clock.time() - t0:.0f} s. Agents saved in {checkpoint}")

    # ---- test on held-out weeks, against the baselines on the same weeks
    names = [n for n in rg.strategy_names(a.compare) if n != "marl"]
    strategies = {n: (lambda sim, n=n: rg.STRATEGIES[n](a, sim)) for n in names}
    label = f"marl-{a.learner}"
    strategies[label] = lambda sim: marl_strategy(learners, observer, a.learner)
    print(f"\n=== Test: {len(test_starts)} held-out weeks, same drivers and posted prices ===")
    if "central" in names:
        print(f"(central: solving the fleet plan, up to {a.solver_time_limit:g} s per solve...)")
    results = evaluate(a, scenario, strategies, test_starts)
    print_evaluation(results)
    with open(folder / "evaluation.csv", "w", newline="") as f:
        out = csv.DictWriter(f, fieldnames=EVAL_FIELDS)
        out.writeheader()
        for name, runs in results.items():
            for start, r in zip(test_starts, runs):
                s = summarize([r])
                out.writerow({"strategy": name, "start": f"{start:%Y-%m-%d}",
                              **{k: round(s[k], 4) for k in EVAL_FIELDS[2:]}})
    print(f"\nSaved {folder / 'training.csv'} and {folder / 'evaluation.csv'}")
    if not a.no_plot:
        path = plot_training(rows, results, label, folder / "training_curve.png", a.learner)
        print(f"Saved {path}")
    print(f"\nRun the trained agents anywhere:\n  python run_greedy.py --strategy greedy,marl "
          f"--marl-checkpoint \"{checkpoint}\" --plot")


def plot_training(rows, results, label, path: Path, learner: str) -> Path:
    """Training curve: reward and $/kWh per episode (with a moving average), and
    the test $/kWh of every strategy as dashed lines."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    days = [r["simulated_days"] for r in rows]
    window = max(1, len(rows) // 15)

    def smooth(values):
        out = []
        for i in range(len(values)):
            part = values[max(0, i - window + 1): i + 1]
            out.append(sum(part) / len(part))
        return out

    fig, axes = plt.subplots(1, 3, figsize=(15, 4.2))
    panels = [("reward_per_driver_day", "Reward per driver per day ($)"),
              ("per_kwh", "Price paid ($/kWh; training weeks differ by season)"),
              ("on_peak_share", "Share of energy bought on-peak")]
    for ax, (key, title) in zip(axes, panels):
        values = [r[key] for r in rows]
        if window > 1:
            ax.plot(days, values, color="#9db4c9", linewidth=0.8, label="each training episode")
            ax.plot(days, smooth(values), color="#1f5f8b", linewidth=2, label=f"average of the last {window} episodes")
        else:
            ax.plot(days, values, color="#1f5f8b", linewidth=1.6, label="each training episode")
        ax.set_title(title)
        ax.set_xlabel("simulated days of training")
        ax.grid(alpha=0.3)
    colors = {"always": "#b5651d", "greedy": "#2e7d32", "central": "#6a1b9a", label: "#c62828"}
    for name, runs in results.items():
        s = summarize(runs)
        axes[1].axhline(s["per_kwh"], linestyle="--", linewidth=1.2, color=colors.get(name, "gray"),
                        label=f"{name}, test weeks: ${s['per_kwh']:.3f}")
    axes[1].legend(fontsize=8)
    axes[0].legend(fontsize=8)
    fig.suptitle(f"Independent MARL agents ({learner}): training on random weeks, random starting charge")
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path


if __name__ == "__main__":
    main()
