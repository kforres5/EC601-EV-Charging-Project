"""Train one independent learner per car, save and load them, and evaluate.

Every car has its own learner (LinTSAgent or PPOAgent). They all act in the same
simulation at the same time, each from its own observation, each learning only
from its own reward. To any one learner, the other cars are just part of the
world (a work charger is free or it isn't).

Episode loop (run_episode):
    for every 15-minute step:
        each car that has a real choice (more than one possible action):
            - learns from the reward since its last decision
            - picks its next action
        cars with nothing to decide (driving, battery full) just WAIT
        the environment runs the step and returns each car's reward
How much reward a decision is credited with depends on the learner:
    credit = "action" (bandit): the action's own step, or the whole station trip
    credit = "all"    (PPO):    everything until the car's next decision

Checkpoint folder (save_checkpoint / load_checkpoint):
    agents.json     learner type, each car's driver and home charger, the
                    observation and reward settings, training so far
    ev-1.npz / ev-1.zip, ...    one file per car
"""
from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from ..commute import CommuteResult, CommuteSimulation
from ..driver import DriverProfile
from ..ev import EV
from ..strategies.marl import MARLStrategy
from .env import ChargingEnv, Scenario
from .observation import ACTION_NAMES, L2_TOPUP, N_ACTIONS, OBS_NAMES, OBS_SIZE, WAIT, Observer
from .reward import RewardConfig

LEARNERS = ("lints", "ppo")


def make_learner(kind: str, seed: Optional[int] = None, **settings):
    if kind == "lints":
        from .lints import LinTSAgent
        return LinTSAgent(OBS_SIZE, N_ACTIONS, seed=seed, **settings)
    if kind == "ppo":
        from .ppo import PPOAgent
        return PPOAgent(OBS_SIZE, N_ACTIONS, seed=seed, **settings)
    raise ValueError(f"unknown learner {kind!r}; use one of {LEARNERS}")


def make_learners(kind: str, agent_ids, seed: int = 0, **settings) -> dict:
    """One independent learner per car, each with its own random seed."""
    return {a: make_learner(kind, seed=seed + i, **settings) for i, a in enumerate(agent_ids)}


# ------------------------------------------------------------------ one episode
def run_episode(env: ChargingEnv, learners: dict, train: bool = True, seed: Optional[int] = None,
                start: Optional[datetime] = None, soc: Optional[float] = None) -> tuple[CommuteResult, dict]:
    """One episode. Returns the simulation's result and
    {"reward": total reward per agent, "parts": reward pieces summed over agents,
     "actions": how often each action was taken}."""
    obs, infos = env.reset(seed=seed, start=start, soc=soc)
    agents = list(env.agents)
    open_decision: dict[str, Optional[list]] = {a: None for a in agents}   # [reward so far, steps, is a trip]
    total = {a: 0.0 for a in agents}
    parts: dict[str, float] = {}
    counts = np.zeros(N_ACTIONS, dtype=np.int64)
    while env.agents:
        actions = {}
        for a in agents:
            if not infos[a]["has_choice"]:
                actions[a] = WAIT
                continue
            learner, mask = learners[a], infos[a]["action_mask"]
            if train and open_decision[a] is not None:
                learner.learn(open_decision[a][0], obs[a], mask, False)
            actions[a] = learner.act(obs[a], mask, explore=train)
            counts[actions[a]] += 1
            open_decision[a] = [0.0, 0, actions[a] >= L2_TOPUP]
        on_trip = {a: infos[a]["on_visit"] for a in agents}
        obs, rewards, _, truncations, infos = env.step(actions)
        for a in agents:
            total[a] += rewards[a]
            for k, v in infos[a]["reward_parts"].items():
                parts[k] = parts.get(k, 0.0) + v
            d = open_decision[a]
            if d is None:
                continue
            # bandit: the action's own step, plus the rest of a station trip
            if learners[a].credit == "all" or d[1] == 0 or (d[2] and (on_trip[a] or infos[a]["on_visit"])):
                d[0] += rewards[a]
            d[1] += 1
        if all(truncations.values()) and train:
            for a in agents:
                if open_decision[a] is not None:
                    learners[a].learn(open_decision[a][0], obs[a], infos[a]["action_mask"], True)
    return env.result(), {"reward": total, "parts": parts, "actions": counts}


# ------------------------------------------------------------------ training
def train(env: ChargingEnv, learners: dict, days: float, seed: int = 0,
          on_episode: Optional[Callable[[int, CommuteResult, dict], None]] = None) -> int:
    """Train for `days` simulated days (whole episodes). Returns episodes run."""
    episodes = max(1, round(days / env.scenario.episode_days))
    for i in range(episodes):
        for learner in learners.values():
            learner.set_progress(i / episodes)
        result, stats = run_episode(env, learners, train=True, seed=seed if i == 0 else None)
        if on_episode is not None:
            on_episode(i + 1, result, stats)
    return episodes


# ------------------------------------------------------------------ evaluation
def simulate(scenario: Scenario, strategy_for: Callable[[CommuteSimulation], object],
             start: datetime, soc: float = 0.5, record: bool = False) -> CommuteResult:
    """Run the scenario's drivers for one episode with any strategy (a baseline,
    or MARLStrategy with trained agents), through the plain CommuteSimulation."""
    cfg = replace(scenario.cfg, start=start, end=start + timedelta(days=scenario.episode_days))
    sim = CommuteSimulation(cfg, record=record)
    strategy = strategy_for(sim)
    for agent, (profile, home) in zip(scenario.agent_ids, scenario.drivers):
        sim.add_driver(EV.from_vehicle(agent, cfg.vehicle, soc=min(soc, scenario.target_soc),
                                       required_soc=scenario.target_soc, driver=profile,
                                       strategy=strategy), home)
    return sim.run()


def marl_strategy(learners: dict, observer: Optional[Observer] = None, kind: Optional[str] = None) -> MARLStrategy:
    """Trained agents as a simulation strategy (no exploration, no learning)."""
    kind = kind or next(iter(learners.values())).kind
    return MARLStrategy(agents=learners, observer=observer or Observer(), name=f"marl-{kind}")


def summarize(results: list[CommuteResult]) -> dict:
    """Totals over one or more runs of the same drivers."""
    evs = [e for r in results for e in r.ev_results]
    kwh = sum(e.energy_kwh for e in evs)
    energy = sum(e.energy_cost for e in evs)
    fixed = sum(e.fixed_cost for e in evs)
    return {   # per_kwh: energy only (fixed fees don't depend on the strategy)
        "cost": energy + fixed, "energy_cost": energy, "fixed_cost": fixed,
        "kwh": kwh, "per_kwh": energy / kwh if kwh else 0.0,
        "on_peak_share": sum(e.on_peak_kwh for e in evs) / kwh if kwh else 0.0,
        "work_kwh": sum(e.work_kwh for e in evs), "public_kwh": sum(e.public_kwh for e in evs),
        "public_hours": sum(e.public_hours for e in evs),
        "wait_h": sum(e.work_waiting_hours + e.public_waiting_hours for e in evs),
        "missed": sum(e.missed_goal for e in evs), "driver_runs": len(evs),
        "hours_below_buffer": sum(e.hours_below_buffer for e in evs),
        "end_soc": sum(e.final_soc for e in evs) / len(evs) if evs else 0.0,
    }


# ------------------------------------------------------------------ checkpoints
def _profile_dict(p: DriverProfile) -> dict:
    return {"work_start": p.work_start.strftime("%H:%M"), "work_end": p.work_end.strftime("%H:%M"),
            "commute_miles": p.commute_miles, "commute_minutes": p.commute_minutes,
            "work_days": list(p.work_days), "value_of_time_per_hour": p.value_of_time_per_hour,
            "errand_seed": p.errands.seed if p.errands is not None else None,
            "errand_region": p.errands.pool.region if p.errands is not None else None}


def _profile(d: dict) -> DriverProfile:
    return DriverProfile(work_start=time.fromisoformat(d["work_start"]), work_end=time.fromisoformat(d["work_end"]),
                         commute_miles=d["commute_miles"], commute_minutes=d["commute_minutes"],
                         work_days=tuple(d["work_days"]),
                         value_of_time_per_hour=d.get("value_of_time_per_hour"),
                         errands=_errands(d))


def _errands(d: dict):
    if d.get("errand_seed") is None:
        return None
    from ..errands import ErrandModel, load_errand_pool
    return ErrandModel(load_errand_pool(d.get("errand_region")), int(d["errand_seed"]))


def save_checkpoint(folder: Path | str, learners: dict, scenario: Scenario, observer: Observer,
                    reward: RewardConfig, trained_days: float = 0.0, extra: Optional[dict] = None) -> Path:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    kind = next(iter(learners.values())).kind
    agents = []
    for agent, (profile, home) in zip(scenario.agent_ids, scenario.drivers):
        path = learners[agent].save(folder / agent)
        agents.append({"id": agent, "home_charger": home, "driver": _profile_dict(profile), "file": path.name})
    meta = {"learner": kind, "trained_days": trained_days, "agents": agents,
            "observation": list(OBS_NAMES), "actions": list(ACTION_NAMES),
            "observer": {"goal_hours": observer.goal_hours, "topup_hours": observer.topup_hours,
                         "min_visit_kwh": observer.min_visit_kwh, "show_queue": observer.show_queue},
            "reward": reward.to_dict(), "target_soc": scenario.target_soc,
            "episode_days": scenario.episode_days}
    meta.update(extra or {})
    (folder / "agents.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return folder


def load_checkpoint(folder: Path | str) -> tuple[dict, dict]:
    """(learners by car id, the saved agents.json). `meta["observer"]` and
    `meta["drivers"]` are rebuilt as an Observer and [(DriverProfile, home charger)]."""
    folder = Path(folder)
    file = folder / "agents.json"
    if not file.exists():
        raise FileNotFoundError(f"no agents.json in {folder}: point at a checkpoint folder "
                                "made by train_marl.py (outputs/runX_train-.../checkpoint)")
    meta = json.loads(file.read_text(encoding="utf-8"))
    if tuple(meta["observation"]) != OBS_NAMES or tuple(meta["actions"]) != ACTION_NAMES:
        raise ValueError(f"{folder} was trained with a different observation or action list; retrain it")
    if meta["learner"] == "lints":
        from .lints import LinTSAgent as cls
    else:
        from .ppo import PPOAgent as cls
    learners = {a["id"]: cls.load(folder / a["file"]) for a in meta["agents"]}
    meta["observer"] = Observer(**meta["observer"])
    meta["drivers"] = [(_profile(a["driver"]), a["home_charger"]) for a in meta["agents"]]
    return learners, meta
