"""Figures and summary numbers for team_notes/MARL_Results.md.

Reads every rows CSV that scripts/marl_results.py wrote into one folder (for the
pushback experiments: outputs/pushback/rows, made by scripts/run_pushback_experiments.py)
and writes summary.csv (one line per scenario and strategy) and the report's charts.

    python scripts/marl_report.py --rows outputs/pushback/rows --out team_notes/figures

Cost to drive: energy left in the battery at the end of the week (end minus start) is
valued at central's $/kWh in the same scenario and the same week, and taken out of both
the cost and the kWh. Each week is compared with central on the same week (paired), then
averaged over the test weeks. (A same-week reference matters here: prices differ a lot
between the held-out months, e.g. January against April.)
"""
from __future__ import annotations

import argparse
import csv
import statistics as st
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

SEASON = {1: "Winter (Jan)", 4: "Spring (Apr)", 7: "Summer (Jul)", 10: "Fall (Oct)"}
COLORS = {"greedy": "#9aa0a6", "always": "#dadce0", "central": "#202124", "bandit": "#1a73e8",
          "ppo": "#8ab4f8", "bandit-pen5": "#e8710a", "bandit-queue": "#188038"}
LABELS = {"greedy": "Greedy", "always": "Always charge", "central": "Central", "bandit": "Bandit",
          "ppo": "PPO", "bandit-pen5": "Bandit, 5x buffer penalty", "bandit-queue": "Bandit, sees the queue"}


def family(name: str) -> str:
    """bandit-s0 -> bandit, bandit-pen5-s1 -> bandit-pen5, ppo-s2 -> ppo."""
    head, _, tail = name.rpartition("-s")
    return head if head and tail.isdigit() else name


def load(folder: Path):
    rows, prof = [], []
    for p in sorted(folder.glob("*.csv")):
        with open(p, newline="") as fh:
            (prof if p.stem.endswith("_work_profile") else rows).extend(csv.DictReader(fh))
    return rows, prof


def f(r, k):
    return float(r[k])


class Stats:
    def __init__(self, rows):
        self.by = defaultdict(dict)                 # (scenario, strategy) -> week -> row
        for r in rows:
            self.by[(r["scenario"], r["strategy"])][r["week"]] = r
        self.scenarios = sorted({s for s, _ in self.by})
        self.p_ref = {}                             # scenario -> {week: central's $/kWh that week}
        for sc in self.scenarios:
            c = self.by.get((sc, "central"))
            if c:
                self.p_ref[sc] = {w: f(r, "energy_cost") / f(r, "kwh_bought") for w, r in c.items()}

    def strategies(self, sc):
        return sorted(s for x, s in self.by if x == sc)

    def seeds(self, sc, fam):
        return [s for s in self.strategies(sc) if family(s) == fam]

    def stored(self, r):
        return (f(r, "end_kwh") - f(r, "start_kwh")) / f(r, "efficiency")

    def drive(self, sc, r):
        p = self.p_ref[sc][r["week"]]
        return (f(r, "energy_cost") - p * self.stored(r)) / (f(r, "kwh_bought") - self.stored(r))

    def gaps(self, sc, strat, months=None):
        """Paired weekly gaps to central (fractions)."""
        c, d = self.by[(sc, "central")], self.by[(sc, strat)]
        return [self.drive(sc, r) / self.drive(sc, c[w]) - 1 for w, r in d.items()
                if w in c and (months is None or int(w[5:7]) in months)]

    def summary(self, sc, strat):
        rs = list(self.by[(sc, strat)].values())
        g = self.gaps(sc, strat)
        kwh = sum(f(r, "kwh_bought") for r in rs)
        cap = sum(f(r, "work_window_h") * int(r["work_chargers"]) for r in rs)
        busy = sum(f(r, "work_charging_h") + f(r, "work_plugged_idle_h") for r in rs)
        return {
            "scenario": sc, "strategy": strat, "weeks": len(rs),
            "gap_mean": st.mean(g), "gap_sd": st.stdev(g) if len(g) > 1 else 0.0,
            "price_bought": sum(f(r, "energy_cost") for r in rs) / kwh,
            "price_drive": st.mean(self.drive(sc, r) for r in rs),
            "cost_drive_per_driver_week": st.mean((f(r, "energy_cost") - self.p_ref[sc][r["week"]] * self.stored(r))
                                                  / int(r["drivers"]) for r in rs),
            "end_soc": st.mean(f(r, "end_soc") for r in rs),
            "missed": sum(int(r["missed_driver_weeks"]) for r in rs),
            "driver_weeks": sum(int(r["drivers"]) for r in rs),
            "trips_below": sum(int(r["trips_below_buffer"]) for r in rs), "trips": sum(int(r["trips"]) for r in rs),
            "hours_below": sum(f(r, "hours_below_buffer") for r in rs),
            "shortfall_kwh": sum(f(r, "shortfall_kwh") for r in rs),
            "min_soc": min(f(r, "min_soc") for r in rs),
            "work_share": sum(f(r, "work_kwh") for r in rs) / kwh,
            "public_share": sum(f(r, "public_kwh") for r in rs) / kwh,
            "on_peak_share": sum(f(r, "on_peak_kwh") for r in rs) / kwh,
            "work_wait_h": sum(f(r, "work_wait_h") for r in rs),
            "public_visits": sum(int(r["public_visits"]) for r in rs),
            "way_home": sum(int(r["way_home_visits"]) for r in rs),
            "work_busy": busy / cap if cap else 0.0,
            "site_bills": sum(f(r, "work_site_cost") + f(r, "public_site_cost") for r in rs),
        }


MAIN = [("default", "Default: 10 drivers, 3 work chargers, $0.25/kWh"),
        ("crowded-s3", "Crowded: 12 drivers, 1 work charger, $0.25/kWh"),
        ("cheap-s3", "Cheap work: 12 drivers, 1 work charger, $0.10/kWh")]


def fig_main(S, out):
    fig, axes = plt.subplots(1, 3, figsize=(13, 3.8), sharex=True)
    for ax, (sc, title) in zip(axes, MAIN):
        items = [(LABELS["greedy"], COLORS["greedy"], S.gaps(sc, "greedy"))]
        for fam in ("bandit", "ppo"):
            for s in S.seeds(sc, fam):
                items.append((f"{LABELS[fam]} seed {s[-1]}", COLORS[fam], S.gaps(sc, s)))
        for i, (label, color, g) in enumerate(items):
            y = len(items) - 1 - i
            m, sd = 100 * st.mean(g), 100 * (st.stdev(g) if len(g) > 1 else 0)
            m = 0.0 if abs(m) < 0.05 else m
            ax.plot([m - sd, m + sd], [y, y], color=color, lw=2)
            ax.plot([m], [y], "o", color=color, ms=7)
            ax.text(m + sd + 1, y, f"{m:+.1f}%", va="center", fontsize=8, color="#5f6368")
        ax.axvline(0, color="#202124", lw=1)
        ax.set_yticks(range(len(items)), [it[0] for it in reversed(items)], fontsize=8)
        ax.set_title(title, fontsize=9, loc="left")
        ax.grid(axis="x", alpha=0.3)
        ax.set_xlabel("cost to drive vs central, % (dot = mean, line = ±1 sd over 18 test weeks)", fontsize=7)
    fig.suptitle("Gap to the central controller by scenario (0 = central)", fontsize=11)
    fig.tight_layout()
    fig.savefig(out / "fig_gap_main.png", dpi=150)
    plt.close(fig)


def fig_seasons(S, out):
    fams = ["greedy", "bandit", "ppo"]
    seasons = sorted(SEASON)
    fig, axes = plt.subplots(1, 3, figsize=(13, 3.4), sharey=True)
    for ax, (sc, title) in zip(axes, MAIN):
        width = 0.26
        for k, fam in enumerate(fams):
            vals = []
            for m in seasons:
                g = [x for s in S.seeds(sc, fam) for x in S.gaps(sc, s, {m})]
                vals.append(100 * st.mean(g) if g else 0)
            ax.bar([i + (k - 1) * width for i in range(len(seasons))], vals, width, color=COLORS[fam], label=LABELS[fam])
        ax.axhline(0, color="#202124", lw=1)
        ax.set_xticks(range(len(seasons)), [SEASON[m] for m in seasons], fontsize=8)
        ax.set_title(title.split(":")[0], fontsize=9, loc="left")
        ax.grid(axis="y", alpha=0.3)
    axes[0].set_ylabel("cost to drive vs central, %", fontsize=8)
    axes[-1].legend(fontsize=8)
    fig.suptitle("Gap to central by season of the held-out month (training seeds pooled)", fontsize=11)
    fig.tight_layout()
    fig.savefig(out / "fig_gap_by_season.png", dpi=150)
    plt.close(fig)


def fig_goal(S, out):
    fams = ["central", "greedy", "bandit", "ppo", "always"]
    fig, axes = plt.subplots(1, 2, figsize=(13, 3.4))
    width = 0.16
    for k, fam in enumerate(fams):
        missed, hours = [], []
        for sc, _ in MAIN:
            sm = [S.summary(sc, s) for s in (S.seeds(sc, fam) or [fam])]
            missed.append(100 * st.mean(x["missed"] / x["driver_weeks"] for x in sm))
            hours.append(st.mean(x["hours_below"] / x["driver_weeks"] for x in sm))
        xs = [i + (k - 2) * width for i in range(len(MAIN))]
        axes[0].bar(xs, missed, width, color=COLORS[fam], label=LABELS[fam], edgecolor="#5f6368", lw=0.3)
        axes[1].bar(xs, hours, width, color=COLORS[fam], edgecolor="#5f6368", lw=0.3)
    for ax, t in zip(axes, ("Driver-weeks with a trip ending below the 20% buffer, %",
                            "Hours below the buffer per driver-week")):
        ax.set_xticks(range(len(MAIN)), [m[1].split(":")[0] for m in MAIN])
        ax.set_title(t, fontsize=9, loc="left")
        ax.grid(axis="y", alpha=0.3)
    axes[0].legend(fontsize=8)
    fig.suptitle("Charge goal (MARL: mean of 3 training seeds)", fontsize=11)
    fig.tight_layout()
    fig.savefig(out / "fig_charge_goal.png", dpi=150)
    plt.close(fig)


def fig_queue(prof, out):
    want = dict(MAIN[1:])
    fams = ["central", "greedy", "bandit", "ppo"]
    acc = defaultdict(list)
    for r in prof:
        if r["scenario"] in want and family(r["strategy"]) in fams:
            acc[(r["scenario"], family(r["strategy"]), int(r["slot"]) // 2)].append(float(r["waiting"]))
    fig, axes = plt.subplots(1, 2, figsize=(13, 3.4), sharey=True)
    for ax, (sc, title) in zip(axes, want.items()):
        for fam in fams:
            hs = [h for h in range(12, 38) if acc.get((sc, fam, h))]
            ax.plot([h / 2 for h in hs], [st.mean(acc[(sc, fam, h)]) for h in hs], color=COLORS[fam],
                    lw=2, ls="--" if fam == "ppo" else "-", label=LABELS[fam])
        ax.set_title(title, fontsize=9, loc="left")
        ax.set_xlabel("hour of day (weekdays)", fontsize=8)
        ax.grid(alpha=0.3)
    axes[0].set_ylabel("cars waiting for a work charger", fontsize=8)
    axes[0].legend(fontsize=8)
    fig.suptitle("Cars waiting for the one work charger, weekday average over the test weeks", fontsize=11)
    fig.tight_layout()
    fig.savefig(out / "fig_work_queue.png", dpi=150)
    plt.close(fig)


def fig_ablation(S, out):
    scen = [("crowded-s3", "Crowded"), ("cheap-s3", "Cheap work")]
    fams = ["bandit", "bandit-pen5", "bandit-queue"]
    fig, axes = plt.subplots(1, 3, figsize=(13, 3.4))
    width = 0.26
    for k, fam in enumerate(fams):
        gap, missed, hours = [], [], []
        for sc, _ in scen:
            ss = S.seeds(sc, fam)
            gap.append(st.mean(100 * st.mean(S.gaps(sc, s)) for s in ss))
            sm = [S.summary(sc, s) for s in ss]
            missed.append(100 * st.mean(x["missed"] / x["driver_weeks"] for x in sm))
            hours.append(st.mean(x["hours_below"] / x["driver_weeks"] for x in sm))
        xs = [i + (k - 1) * width for i in range(len(scen))]
        axes[0].bar(xs, gap, width, color=COLORS[fam], label=LABELS[fam])
        axes[1].bar(xs, missed, width, color=COLORS[fam])
        axes[2].bar(xs, hours, width, color=COLORS[fam])
    for ax, t in zip(axes, ("Cost to drive vs central, %", "Driver-weeks below the buffer, %",
                            "Hours below the buffer per driver-week")):
        ax.set_xticks(range(len(scen)), [s[1] for s in scen])
        ax.set_title(t, fontsize=9, loc="left")
        ax.grid(axis="y", alpha=0.3)
    axes[0].legend(fontsize=8)
    fig.suptitle("Ablations (bandit, mean of 3 training seeds)", fontsize=11)
    fig.tight_layout()
    fig.savefig(out / "fig_ablations.png", dpi=150)
    plt.close(fig)


def fig_drivers(S, out):
    groups = [("crowded", "Crowded: 1 work charger, $0.25/kWh"), ("cheap", "Cheap work: 1 work charger, $0.10/kWh")]
    fig, axes = plt.subplots(1, 2, figsize=(13, 3.4), sharey=True)
    for ax, (g, title) in zip(axes, groups):
        for k, fam in enumerate(["greedy", "bandit"]):
            xs, ys = [], []
            for i, seed in enumerate((3, 4, 5)):
                sc = f"{g}-s{seed}"
                for s in (S.seeds(sc, fam) or ([fam] if (sc, fam) in S.by else [])):
                    xs.append(i + (k - 0.5) * 0.25)
                    ys.append(100 * st.mean(S.gaps(sc, s)))
            ax.scatter(xs, ys, color=COLORS[fam], s=40,
                       label=LABELS[fam] + (" (each dot a training seed)" if fam == "bandit" else ""))
        ax.axhline(0, color="#202124", lw=1)
        ax.set_xticks(range(3), ["driver sample 3", "driver sample 4", "driver sample 5"], fontsize=8)
        ax.set_title(title, fontsize=9, loc="left")
        ax.grid(axis="y", alpha=0.3)
    axes[0].set_ylabel("cost to drive vs central, %", fontsize=8)
    axes[0].legend(fontsize=8)
    fig.suptitle("Gap to central for three different samples of 12 NHTS drivers", fontsize=11)
    fig.tight_layout()
    fig.savefig(out / "fig_driver_samples.png", dpi=150)
    plt.close(fig)


def fig_sweep(S, out):
    fig, axes = plt.subplots(1, 2, figsize=(13, 3.4), sharey=True)
    for ax, (g, title) in zip(axes, (("crowded", "Work charging $0.25/kWh"), ("cheap", "Work charging $0.10/kWh"))):
        for fam in ("greedy", "bandit"):
            xs, ms = [], []
            for n, sc in ((1, f"{g}-s3"), (2, f"{g}-2ch"), (3, f"{g}-3ch")):
                ss = S.seeds(sc, fam) or ([fam] if (sc, fam) in S.by else [])
                gs = [100 * st.mean(S.gaps(sc, s)) for s in ss]
                if gs:
                    xs.append(n)
                    ms.append(st.mean(gs))
                    if len(gs) > 1:
                        ax.vlines(n, min(gs), max(gs), color=COLORS[fam], lw=3, alpha=0.4)
            ax.plot(xs, ms, "o-", color=COLORS[fam],
                    label=LABELS[fam] + (" (seed mean; bar = seed range)" if fam == "bandit" else ""))
        ax.axhline(0, color="#202124", lw=1)
        ax.set_xticks([1, 2, 3])
        ax.set_xlabel("work chargers (12 drivers, 30% without a home charger)", fontsize=8)
        ax.set_title(title, fontsize=9, loc="left")
        ax.grid(alpha=0.3)
    axes[0].set_ylabel("cost to drive vs central, %", fontsize=8)
    axes[0].legend(fontsize=8)
    fig.suptitle("Gap to central by number of work chargers", fontsize=11)
    fig.tight_layout()
    fig.savefig(out / "fig_charger_sweep.png", dpi=150)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    rows, prof = load(a.rows)
    S = Stats(rows)
    with open(a.out / "summary.csv", "w", newline="") as fh:
        w = None
        for sc in S.scenarios:
            if sc not in S.p_ref:
                continue
            for s in S.strategies(sc):
                d = S.summary(sc, s)
                if w is None:
                    w = csv.DictWriter(fh, fieldnames=list(d), lineterminator="\n")
                    w.writeheader()
                w.writerow({k: round(v, 5) if isinstance(v, float) else v for k, v in d.items()})
    for fn in (fig_main, fig_seasons, fig_goal, fig_ablation, fig_drivers, fig_sweep):
        try:
            fn(S, a.out)
        except (KeyError, st.StatisticsError, ValueError, IndexError) as exc:
            print(f"skipped {fn.__name__}: {exc!r}")
    try:
        fig_queue(prof, a.out)
    except (KeyError, st.StatisticsError, ValueError) as exc:
        print(f"skipped fig_queue: {exc!r}")
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
