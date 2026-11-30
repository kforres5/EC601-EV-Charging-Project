"""Independent multi-agent reinforcement learning (MARL) for the drivers.

    observation.py   what one driver's agent sees (numbers from its PlanningView) and the actions
    reward.py        the driver reward (money, time, charge-goal penalty)
    env.py           ChargingEnv: CommuteSimulation as a multi-agent environment (reset / step)
    lints.py         learner 1: contextual bandit (linear Thompson sampling)
    ppo.py           learner 2: PPO (Stable-Baselines3, with action masks)
    training.py      train one independent learner per car, checkpoints, evaluation

The trained agents run in the simulation through strategies/marl.py (MARLStrategy).
Plan, decisions and results: team_notes/MARL_Agent_Plan.md.
"""
