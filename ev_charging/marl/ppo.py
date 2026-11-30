"""Learner 2: PPO (Proximal Policy Optimization), one independent agent per car.

Each car has its own small neural network (policy + value) and its own
experience; nothing is shared between cars (independent PPO, as in Rate et al.).
The PPO itself is Stable-Baselines3's, in the action-mask version from
sb3-contrib (MaskablePPO), so impossible actions are never sampled.

Stable-Baselines3 normally drives one agent in one environment. Here ten agents
act at once in one simulation, so training.py runs the loop and each PPOAgent
feeds its own Stable-Baselines3 rollout buffer:
  - act(): sample an action from the policy (remembering its value and probability)
  - learn(): store that decision with the reward that followed; every `n_steps`
    decisions, run PPO's update (model.train()) and start a new buffer
Rewards are summed until the car's next real decision, so steps with nothing to
decide (driving, battery full) don't fill the buffer. Episodes end by time, not
because anything finished, so the last decision of an episode is credited with
the value of the state it ended in (bootstrapping).

Needs: pip install stable-baselines3 sb3-contrib   (installs PyTorch)
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np


def _require():
    try:
        import gymnasium
        import torch
        from sb3_contrib import MaskablePPO
        from stable_baselines3.common.logger import Logger
    except ImportError as exc:      # pragma: no cover
        raise ImportError("the PPO learner needs Stable-Baselines3: "
                          "pip install stable-baselines3 sb3-contrib") from exc
    return gymnasium, torch, MaskablePPO, Logger


class PPOAgent:
    kind = "ppo"
    credit = "all"           # learns from every reward until its next decision

    def __init__(self, obs_size: int, n_actions: int, seed: Optional[int] = None,
                 n_steps: int = 512, batch_size: int = 64, n_epochs: int = 10,
                 gamma: float = 0.98, gae_lambda: float = 0.95, learning_rate: float = 1e-3,
                 ent_coef: float = 0.005, net: tuple[int, ...] = (64, 64),
                 final_fraction: float = 0.1, reward_scale: float = 1.0, _model=None) -> None:
        """n_steps: decisions collected between updates (a car makes roughly 100-300 a week).
        gamma: discount per decision (0.98: a reward 50 decisions ahead, about half a
        day of decisions, still counts ~37%; the day-ahead need is in the observation).
        ent_coef: bonus for keeping the policy random early on (exploration).
        final_fraction: the learning rate falls in a straight line to this share of
        its starting value by the end of training, and the exploration bonus to 0
        (set_progress), so the policies settle. 1.0 = keep both constant.
        Defaults picked from short trials (team_notes/MARL_Agent_Plan.md)."""
        gym, torch, MaskablePPO, Logger = _require()
        torch.set_num_threads(1)
        self.obs_size, self.n_actions = obs_size, n_actions
        self.reward_scale = reward_scale
        self._torch = torch
        if _model is None:
            _model = MaskablePPO(
                "MlpPolicy", _spaces_env(gym, obs_size, n_actions), n_steps=n_steps,
                batch_size=batch_size, n_epochs=n_epochs, gamma=gamma, gae_lambda=gae_lambda,
                learning_rate=learning_rate, ent_coef=ent_coef, seed=seed, device="cpu", verbose=0,
                policy_kwargs=dict(net_arch=list(net)))
        self.model = _model
        self.final_fraction = final_fraction
        self._base_lr = float(self.model.learning_rate)
        self._base_ent = float(self.model.ent_coef)
        self.progress = 0.0
        self.model.set_logger(Logger(None, []))
        self.buffer = self.model.rollout_buffer
        self.buffer.reset()
        self.updates = 0
        self.decisions = 0
        self._pending = None            # the decision waiting for its reward
        self._episode_start = True

    # ------------------------------------------------------------ acting
    def _tensor(self, obs):
        return self._torch.as_tensor(np.asarray(obs, dtype=np.float32)[None])

    def act(self, obs, mask, explore: bool = True) -> int:
        mask = np.asarray(mask, dtype=bool)
        if not explore:
            action, _ = self.model.predict(np.asarray(obs, dtype=np.float32), action_masks=mask,
                                           deterministic=True)
            return int(action)
        with self._torch.no_grad():
            action, value, log_prob = self.model.policy(self._tensor(obs), action_masks=mask[None])
        self._pending = (np.asarray(obs, dtype=np.float32)[None], mask[None], action.numpy(), value, log_prob)
        return int(action[0])

    def value(self, obs) -> float:
        with self._torch.no_grad():
            return float(self.model.policy.predict_values(self._tensor(obs))[0, 0])

    # ------------------------------------------------------------ learning
    def set_progress(self, fraction: float) -> None:
        """How far through training we are (0..1): lowers the learning rate and the
        exploration bonus for the updates that follow."""
        self.progress = min(1.0, max(0.0, fraction))
        if self.final_fraction >= 1.0:
            return
        self.model.learning_rate = self._base_lr * (1 - (1 - self.final_fraction) * self.progress)
        self.model._setup_lr_schedule()
        self.model.ent_coef = self._base_ent * (1 - self.progress)

    def learn(self, reward: float, next_obs, next_mask=None, done: bool = False) -> None:
        """Store the last decision with the reward that followed it. `next_obs` is
        what the car sees at its next decision (or at the end of the episode)."""
        if self._pending is None:
            return
        obs, mask, action, value, log_prob = self._pending
        self._pending = None
        reward = reward * self.reward_scale
        next_value = self.value(next_obs)
        if done:        # the episode ended by time: count the value of where it stopped
            reward += self.model.gamma * next_value
        self.buffer.add(obs, action, np.array([reward], dtype=np.float32),
                        np.array([self._episode_start]), value, log_prob, action_masks=mask)
        self._episode_start = done
        self.decisions += 1
        if self.buffer.full:
            self.buffer.compute_returns_and_advantage(
                last_values=self._torch.as_tensor([[0.0 if done else next_value]]), dones=np.array([done]))
            self.model.train()
            self.buffer.reset()
            self.updates += 1

    # ------------------------------------------------------------ files
    def save(self, path: Path | str) -> Path:
        path = Path(path).with_suffix(".zip")
        now = (self.model.learning_rate, self.model.ent_coef)
        self.model.learning_rate, self.model.ent_coef = self._base_lr, self._base_ent   # save the starting values
        self.model._setup_lr_schedule()
        self.model.save(path)
        self.model.learning_rate, self.model.ent_coef = now
        self.model._setup_lr_schedule()
        return path

    @classmethod
    def load(cls, path: Path | str, seed: Optional[int] = None) -> "PPOAgent":
        gym, torch, MaskablePPO, _ = _require()
        model = MaskablePPO.load(Path(path).with_suffix(".zip"), device="cpu")
        obs_size = model.observation_space.shape[0]
        n_actions = int(model.action_space.n)
        model.set_env(_spaces_env(gym, obs_size, n_actions))
        return cls(obs_size, n_actions, _model=model)


def _spaces_env(gym, obs_size: int, n_actions: int):
    """Stable-Baselines3 wants an environment to read the observation and action
    shapes from. The real stepping happens in training.py, so this one is never run."""

    class Spaces(gym.Env):
        observation_space = gym.spaces.Box(-np.inf, np.inf, (obs_size,), np.float32)
        action_space = gym.spaces.Discrete(n_actions)

        def reset(self, *, seed=None, options=None):
            return np.zeros(obs_size, np.float32), {}

        def step(self, action):
            return np.zeros(obs_size, np.float32), 0.0, False, True, {}

        def action_masks(self):
            return np.ones(n_actions, dtype=bool)

    return Spaces()
