"""Run the reviewer-pushback experiments in short pieces (team_notes/MARL_Results.md).

Every call advances the queue for at most --budget seconds, with up to --workers jobs at
a time, then stops; call it again until it prints "ALL DONE". Training runs stop on
time and continue from their last checkpoint (train_marl.py --max-seconds / --resume /
--total-days); evaluations skip the weeks already in their CSV (marl_results.py).
Everything goes to outputs/pushback/ (git-ignored):
    ckpt/<job>/runX_.../checkpoint     trained agents (the newest run holds the latest)
    rows/<scenario>__<what>.csv        test results, read by scripts/marl_report.py
    logs/<job>.log, logs/<job>.done

    python scripts/run_pushback_experiments.py --budget 160      # repeat until ALL DONE
    python scripts/run_pushback_experiments.py --status
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "outputs" / "pushback"
PY = sys.executable
SPLIT = ["--test-months", "2025-01,2025-07,2026-01,2026-04,2026-07,2026-10"]
CROWD = ["--sample-drivers", "--evs", "12", "--no-home-share", "0.3"]
CFGS = {
    "default": [],
    "crowded-s3": CROWD + ["--seed", "3", "--chargers", "1"],
    "cheap-s3": CROWD + ["--seed", "3", "--chargers", "1", "--work-price", "0.10"],
    "crowded-s4": CROWD + ["--seed", "4", "--chargers", "1"],
    "cheap-s4": CROWD + ["--seed", "4", "--chargers", "1", "--work-price", "0.10"],
    "crowded-s5": CROWD + ["--seed", "5", "--chargers", "1"],
    "cheap-s5": CROWD + ["--seed", "5", "--chargers", "1", "--work-price", "0.10"],
    "crowded-2ch": CROWD + ["--seed", "3", "--chargers", "2"],
    "crowded-3ch": CROWD + ["--seed", "3", "--chargers", "3"],
    "cheap-2ch": CROWD + ["--seed", "3", "--chargers", "2", "--work-price", "0.10"],
    "cheap-3ch": CROWD + ["--seed", "3", "--chargers", "3", "--work-price", "0.10"],
}
VARIANTS = {  # learner args, total simulated days (2 passes over the 78 training weeks for the bandit)
    "bandit": (["--learner", "lints"], 1092),
    "bandit-pen5": (["--learner", "lints", "--buffer-penalty", "5"], 1092),
    "bandit-queue": (["--learner", "lints", "--show-queue"], 1092),
    "ppo": (["--learner", "ppo"], 2002),
}
SEEDS = (0, 1, 2)
SLOW_CENTRAL = {c for c in CFGS if c.startswith("cheap")}


def jobs() -> list[dict]:
    """In priority order: main scenarios, ablations, driver samples, charger sweep, PPO."""
    out = []

    def train(cfg, var):
        names = []
        for s in SEEDS:
            name = f"train__{cfg}__{var}-s{s}"
            out.append({"name": name, "kind": "train", "cfg": cfg, "var": var, "seed": s})
            names.append(name)
        return names

    def base(cfg):
        out.append({"name": f"base__{cfg}", "kind": "eval", "cfg": cfg, "strategies": "always,greedy,central",
                    "rows": f"{cfg}__base", "deps": []})

    def marl(cfg, var, deps):
        out.append({"name": f"eval__{cfg}__{var}", "kind": "eval", "cfg": cfg, "strategies": "",
                    "marl": [(f"{var}-s{s}", f"train__{cfg}__{var}-s{s}") for s in SEEDS],
                    "rows": f"{cfg}__{var}", "deps": deps})

    for cfg in ("default", "crowded-s3", "cheap-s3"):
        base(cfg)
        marl(cfg, "bandit", train(cfg, "bandit"))
    for cfg in ("crowded-s3", "cheap-s3"):
        for var in ("bandit-pen5", "bandit-queue"):
            marl(cfg, var, train(cfg, var))
    for cfg in ("crowded-s4", "cheap-s4", "crowded-s5", "cheap-s5", "crowded-2ch", "cheap-2ch",
                "crowded-3ch", "cheap-3ch"):
        base(cfg)
        marl(cfg, "bandit", train(cfg, "bandit"))
    for cfg in ("default", "crowded-s3", "cheap-s3"):
        marl(cfg, "ppo", train(cfg, "ppo"))
    return out


def latest_checkpoint(name: str):
    runs = sorted(glob.glob(str(OUT / "ckpt" / name / "run*" / "checkpoint" / "agents.json")),
                  key=os.path.getmtime)
    for path in reversed(runs):        # newest first; skip one being written right now
        try:
            meta = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        return Path(path).parent, float(meta["trained_days"])
    return None, 0.0


def is_done(job) -> bool:
    if (OUT / "logs" / f"{job['name']}.done").exists():
        return True
    if job["kind"] == "train":
        _, days = latest_checkpoint(job["name"])
        return days >= VARIANTS[job["var"]][1]
    return False


def command(job, seconds: float) -> list[str]:
    cfg = CFGS[job["cfg"]]
    if job["kind"] == "train":
        learner, total = VARIANTS[job["var"]]
        ck, days = latest_checkpoint(job["name"])
        cmd = [PY, "train_marl.py", *learner, *cfg, *SPLIT, "--train-seed", str(job["seed"]),
               "--train-days", str(total - days), "--total-days", str(total), "--cycle-weeks",
               "--max-seconds", str(max(10, seconds - 30)), "--checkpoint-every", "5",
               "--test-weeks", "1", "--compare", "marl", "--no-plot", "--out", str(OUT / "ckpt" / job["name"])]
        if ck is not None:
            cmd += ["--resume", str(ck)]
        return cmd
    slow = job["strategies"] and job["cfg"] in SLOW_CENTRAL
    cmd = [PY, "scripts/marl_results.py", "run", "--scenario", job["cfg"], *cfg, *SPLIT, "--test-weeks", "0",
           "--strategies", job["strategies"], "--solver-time-limit", "15",
           "--max-seconds", str(max(5, seconds - (95 if slow else 40))),
           "--rows", str(OUT / "rows" / f"{job['rows']}.csv")]
    for label, dep in job.get("marl", []):
        ck, _ = latest_checkpoint(dep)
        cmd += ["--marl", f"{label}={ck}"]
    return cmd


def runnable(job, all_jobs) -> bool:
    names = {j["name"]: j for j in all_jobs}
    return all(is_done(names[d]) for d in job.get("deps", []))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget", type=float, default=160)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    (OUT / "logs").mkdir(parents=True, exist_ok=True)
    (OUT / "rows").mkdir(parents=True, exist_ok=True)
    all_jobs = jobs()
    todo = [j for j in all_jobs if not is_done(j)]
    if a.status:
        print(f"{len(all_jobs) - len(todo)}/{len(all_jobs)} jobs done")
        for j in todo:
            extra = ""
            if j["kind"] == "train":
                extra = f" ({latest_checkpoint(j['name'])[1]:g}/{VARIANTS[j['var']][1]} days)"
            print(f"  {j['name']}{extra}")
        return
    if not todo:
        print("ALL DONE")
        return
    t0 = time.time()
    running = {}
    failed = set()
    while True:
        left = a.budget - (time.time() - t0)
        for name, (p, j, log) in list(running.items()):
            if p.poll() is not None:
                log.close()
                text = (OUT / "logs" / f"{name}.log").read_text(errors="replace")[-400:]
                if j["kind"] == "eval" and p.returncode == 0 and "all runs done" in text:
                    (OUT / "logs" / f"{name}.done").write_text("ok\n")
                status = "ok" if p.returncode == 0 else f"exit {p.returncode}"
                if p.returncode != 0:
                    failed.add(name)
                print(f"{time.time() - t0:5.0f}s  {status:6} {name}", flush=True)
                del running[name]
        todo = [j for j in all_jobs if not is_done(j) and j["name"] not in running and j["name"] not in failed]
        if not todo and not running:
            if failed:
                print(f"failed this time: {sorted(failed)} (see outputs/pushback/logs)")
                break
            print("ALL DONE")
            return
        if left > 45:
            # one slow central evaluation runs at all times (they are the long pole), the rest fill in
            slow_of = lambda j: bool(j["kind"] == "eval" and j["strategies"] and j["cfg"] in SLOW_CENTRAL)
            todo.sort(key=lambda j: not slow_of(j))
            for j in todo:
                if len(running) >= a.workers:
                    break
                slow = j["kind"] == "eval" and j["strategies"] and j["cfg"] in SLOW_CENTRAL
                n_slow = sum(slow_of(r[1]) for r in running.values())
                if runnable(j, all_jobs) and (not slow or (left > 140 and n_slow == 0)):
                    log = open(OUT / "logs" / f"{j['name']}.log", "a")
                    p = subprocess.Popen(command(j, left), cwd=REPO, stdout=log, stderr=subprocess.STDOUT)
                    running[j["name"]] = (p, j, log)
                    print(f"{time.time() - t0:5.0f}s  start  {j['name']}", flush=True)
        elif not running:
            break
        if left < -8:
            for name, (p, j, log) in running.items():
                p.kill()
                print(f"{time.time() - t0:5.0f}s  killed {name} (over budget)", flush=True)
            break
        time.sleep(2)
    done = sum(is_done(j) for j in all_jobs)
    print(f"{done}/{len(all_jobs)} jobs done; run again to continue")


if __name__ == "__main__":
    main()
