"""Learner 1: a contextual bandit with linear Thompson sampling (LinTS).

One LinTSAgent per car. For every action it keeps a Bayesian linear model of
"reward if I take this action now", as a function of the observation:

    reward ~ weights[action] . features        features = observation + a constant 1

Choosing (Thompson sampling): for each possible action, draw a plausible reward
from the model's current belief (mean and uncertainty for this observation) and
take the action with the best draw. Actions the model is unsure about get tried;
as data comes in, the draws settle on the best action.

Learning: after the action, update that action's model with the reward it got
(a recursive least-squares update, no gradient steps, no neural network).

A bandit only looks at the reward of the action itself: the 15-minute step for
WAIT / CHARGE, or the whole station trip for a public visit (training.py does
this bookkeeping; see `credit`). It does not plan ahead; that is what PPO adds.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np


class LinTSAgent:
    kind = "lints"
    credit = "action"        # learns from the reward of the action itself

    def __init__(self, obs_size: int, n_actions: int, seed: Optional[int] = None,
                 prior: float = 1.0, explore_scale: float = 0.1, forget: float = 1.0) -> None:
        """prior: ridge strength (bigger = weights start closer to 0, less sure).
        explore_scale: how widely the draws spread around the estimate, in dollars.
        forget: < 1 slowly forgets old data (other drivers keep changing too)."""
        self.obs_size, self.n_actions = obs_size, n_actions
        self.prior, self.explore_scale, self.forget = prior, explore_scale, forget
        d = obs_size + 1
        self.a_inv = np.stack([np.eye(d) / prior for _ in range(n_actions)])   # inverse of X'X + prior I
        self.b = np.zeros((n_actions, d))                                      # X'y
        self.weights = np.zeros((n_actions, d))
        self.counts = np.zeros(n_actions, dtype=np.int64)
        self.rng = np.random.default_rng(seed)
        self._last: Optional[tuple[np.ndarray, int]] = None

    def _features(self, obs) -> np.ndarray:
        return np.append(np.asarray(obs, dtype=np.float64), 1.0)

    def expected(self, obs) -> np.ndarray:
        """The model's reward estimate for every action."""
        return self.weights @ self._features(obs)

    def act(self, obs, mask, explore: bool = True) -> int:
        x = self._features(obs)
        valid = np.flatnonzero(mask)
        score = self.weights[valid] @ x
        if explore:
            var = np.einsum("i,aij,j->a", x, self.a_inv[valid], x)
            score = score + self.explore_scale * np.sqrt(np.maximum(var, 0.0)) * self.rng.standard_normal(len(valid))
        action = int(valid[int(np.argmax(score))])
        self._last = (x, action) if explore else None
        return action

    def set_progress(self, fraction: float) -> None:
        """Nothing to schedule: Thompson sampling explores less as it learns."""

    def learn(self, reward: float, next_obs=None, next_mask=None, done: bool = False) -> None:
        """Update the last action's model with the reward it earned."""
        if self._last is None:
            return
        x, a = self._last
        self._last = None
        if self.forget < 1.0:
            self.a_inv[a] /= self.forget
            self.b[a] *= self.forget
        ax = self.a_inv[a] @ x
        self.a_inv[a] -= np.outer(ax, ax) / (1.0 + x @ ax)
        self.b[a] += reward * x
        self.weights[a] = self.a_inv[a] @ self.b[a]
        self.counts[a] += 1

    # ------------------------------------------------------------ files
    def save(self, path: Path | str) -> Path:
        path = Path(path).with_suffix(".npz")
        np.savez_compressed(path, a_inv=self.a_inv, b=self.b, weights=self.weights, counts=self.counts,
                            settings=np.array([self.prior, self.explore_scale, self.forget]))
        return path

    @classmethod
    def load(cls, path: Path | str, seed: Optional[int] = None) -> "LinTSAgent":
        data = np.load(Path(path).with_suffix(".npz"))
        n_actions, d = data["weights"].shape
        prior, scale, forget = (float(v) for v in data["settings"])
        agent = cls(d - 1, n_actions, seed=seed, prior=prior, explore_scale=scale, forget=forget)
        agent.a_inv, agent.b = data["a_inv"].copy(), data["b"].copy()
        agent.weights, agent.counts = data["weights"].copy(), data["counts"].copy()
        return agent
