"""Poster versions of the main result charts (large type, one point each, 300 dpi).

    python scripts/make_poster_figures.py --rows outputs/pushback/rows --out team_notes/figures/poster

Same data and definitions as scripts/marl_report.py (cost to drive vs central, paired weeks).
"""
from __future__ import annotations

import argparse
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

import marl_report as mr  # noqa: E402

COL = {"central": "#202124", "greedy": "#9aa0a6", "bandit": "#1a73e8", "ppo": "#8ab4f8"}
NAME = {"central": "Central", "greedy": "Greedy", "bandit": "MARL bandit", "ppo": "MARL PPO"}
SCEN = [("default", "3 work chargers\n$0.25/kWh"), ("crowded-s3", "1 work charger\n$0.25/kWh"),
        ("cheap-s3", "1 work charger\n$0.10/kWh")]


def style():
    plt.rcParams.update({
        "font.size": 20, "axes.titlesize": 24, "axes.labelsize": 20, "xtick.labelsize": 18,
        "ytick.labelsize": 18, "legend.fontsize": 17, "axes.spines.top": False, "axes.spines.right": False,
        "axes.titlelocation": "left", "axes.titleweight": "bold", "axes.titlepad": 18,
    })


def per_seed(S, sc, fam, fn):
    """fn(scenario, strategy) for every training seed of a family (or the strategy itself)."""
    names = S.seeds(sc, fam) or [fam]
    return [fn(sc, s) for s in names]


def gap(S):
    return lambda sc, s: 100 * st.mean(S.gaps(sc, s))


def missed(S):
    return lambda sc, s: 100 * S.summary(sc, s)["missed"] / S.summary(sc, s)["driver_weeks"]


def fig_headline(S, out):
    fig, ax = plt.subplots(figsize=(13, 7.5))
    fams = ["greedy", "bandit", "ppo"]
    off = {"greedy": -0.22, "bandit": 0.0, "ppo": 0.22}
    for fam in fams:
        for i, (sc, _) in enumerate(SCEN):
            vals = per_seed(S, sc, fam, gap(S))
            m = st.mean(vals)
            x = i + off[fam]
            if len(vals) > 1:
                ax.vlines(x, min(vals), max(vals), color=COL[fam], lw=5, alpha=0.45)
            ax.plot(x, m, "o", ms=16, color=COL[fam], label=NAME[fam] if i == 0 else None, zorder=3)
            if fam == "bandit":
                ax.annotate(f"+{m:.1f}%", (x, max(vals)), xytext=(0, 14), textcoords="offset points",
                            ha="center", fontsize=20, fontweight="bold", color=COL[fam])
    ax.axhline(0, color=COL["central"], lw=2.5)
    ax.text(2.45, 0.8, "Central = 0", ha="right", va="bottom", fontsize=17, color=COL["central"])
    ax.set_xticks(range(len(SCEN)), [s[1] for s in SCEN])
    ax.set_xlim(-0.5, 2.5)
    ax.set_ylabel("Cost to drive vs central (%)")
    ax.set_title("The scarcer and cheaper the work charger,\nthe further MARL falls behind central")
    ax.grid(axis="y", alpha=0.25)
    ax.legend(loc="upper left", frameon=False)
    fig.text(0.01, 0.01, "Dot = mean of 3 training seeds, bar = range. 18 held-out test weeks in Jan, Apr, Jul, Oct. "
             "10 drivers with 3 chargers, 12 with 1.", fontsize=13, color="#5f6368")
    fig.tight_layout(rect=(0, 0.04, 1, 1))
    fig.savefig(out / "poster_1_gap_to_central.png", dpi=300)
    plt.close(fig)


def fig_queue(prof, out):
    fams = ["greedy", "bandit", "ppo", "central"]
    acc = defaultdict(list)
    for r in prof:
        if r["scenario"] == "cheap-s3" and mr.family(r["strategy"]) in fams:
            acc[(mr.family(r["strategy"]), int(r["slot"]) // 2)].append(float(r["waiting"]))
    fig, ax = plt.subplots(figsize=(13, 7.5))
    for fam in fams:
        hs = [h for h in range(12, 38) if acc.get((fam, h))]
        ax.plot([h / 2 for h in hs], [st.mean(acc[(fam, h)]) for h in hs], color=COL[fam],
                lw=4 if fam != "ppo" else 3.5, ls="--" if fam == "ppo" else "-",
                label=NAME[fam] + (" (nobody waits)" if fam == "central" else ""))
    ax.set_xticks([6, 8, 10, 12, 14, 16, 18], ["6am", "8am", "10am", "noon", "2pm", "4pm", "6pm"])
    ax.set_ylim(0, 5.6)
    ax.set_ylabel("Cars waiting for the work charger")
    ax.set_title("Without coordination, 3-5 cars queue for the one\ncheap work charger every morning")
    ax.grid(axis="y", alpha=0.25)
    ax.legend(loc="upper right", frameon=False)
    fig.text(0.01, 0.01, "12 drivers, 1 work charger at $0.10/kWh; weekday average over 18 held-out test weeks.",
             fontsize=13, color="#5f6368")
    fig.tight_layout(rect=(0, 0.04, 1, 1))
    fig.savefig(out / "poster_2_work_charger_queue.png", dpi=300)
    plt.close(fig)


def fig_missed(S, out):
    sc = "cheap-s3"
    fams = ["central", "greedy", "bandit", "ppo"]
    fig, ax = plt.subplots(figsize=(13, 7.5))
    for i, fam in enumerate(fams):
        vals = per_seed(S, sc, fam, missed(S))
        m = st.mean(vals)
        ax.bar(i, m, 0.6, color=COL[fam])
        if len(vals) > 1:
            ax.vlines(i, min(vals), max(vals), color="#202124", lw=2.5)
        ax.text(i, max(vals) + 1.2, f"{m:.0f}%", ha="center", va="bottom", fontsize=22, fontweight="bold")
    ax.set_xticks(range(len(fams)), [NAME[f] for f in fams])
    ax.set_ylim(0, 48)
    ax.set_ylabel("Driver-weeks below 20% charge (%)")
    ax.set_title("Central keeps every car above 20%;\nMARL misses in 1 of 4 driver-weeks")
    ax.grid(axis="y", alpha=0.25)
    fig.text(0.01, 0.01, "12 drivers, 1 work charger at $0.10/kWh, 18 held-out test weeks (216 driver-weeks). "
             "MARL: mean of 3 training seeds, line = range.", fontsize=13, color="#5f6368")
    fig.tight_layout(rect=(0, 0.04, 1, 1))
    fig.savefig(out / "poster_3_missed_charge_goal.png", dpi=300)
    plt.close(fig)


def fig_drivers(S, out):
    groups = [("A", 3), ("B", 4), ("C", 5)]
    fig, ax = plt.subplots(figsize=(13, 7.5))
    width = 0.34
    for k, (prefix, label, color) in enumerate((("crowded", "1 work charger, $0.25/kWh", "#8ab4f8"),
                                                 ("cheap", "1 work charger, $0.10/kWh", COL["bandit"]))):
        for i, (g, seed) in enumerate(groups):
            vals = per_seed(S, f"{prefix}-s{seed}", "bandit", gap(S))
            m = st.mean(vals)
            x = i + (k - 0.5) * width
            ax.bar(x, m, width, color=color, label=label if i == 0 else None)
            ax.vlines(x, min(vals), max(vals), color="#202124", lw=2.5)
            ax.text(x, max(vals) + 1.5, f"+{m:.0f}%", ha="center", va="bottom", fontsize=18, fontweight="bold")
    ax.axhline(0, color=COL["central"], lw=2.5)
    ax.set_xticks(range(3), [f"Driver group {g}" for g, _ in groups])
    ax.set_ylim(0, 75)
    ax.set_ylabel("MARL bandit: cost to drive vs central (%)")
    ax.set_title("MARL trails central for every group of drivers,\nbut by how much depends on who drives")
    ax.grid(axis="y", alpha=0.25)
    ax.legend(loc="upper left", frameon=False)
    fig.text(0.01, 0.01, "Three random samples of 12 NHTS 2022 drivers. Bar = mean of 3 training seeds, line = range.",
             fontsize=13, color="#5f6368")
    fig.tight_layout(rect=(0, 0.04, 1, 1))
    fig.savefig(out / "poster_4_driver_groups.png", dpi=300)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=Path, default=Path("outputs/pushback/rows"))
    ap.add_argument("--out", type=Path, default=Path("team_notes/figures/poster"))
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    style()
    rows, prof = mr.load(a.rows)
    S = mr.Stats(rows)
    fig_headline(S, a.out)
    fig_queue(prof, a.out)
    fig_missed(S, a.out)
    fig_drivers(S, a.out)
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
