# Independent MARL Agents: Plan

Plan and first results for the project's method (TODO sections 6 and 8): one learning agent per
car, each deciding alone with public information only.
**Status: implemented Nov 16, 2026** on branch `independent-MARL-agents`
(`ev_charging/marl/`, `ev_charging/strategies/marl.py`, `train_marl.py`). See
[First results](#first-results-nov-16) and [Limits and next steps](#limits-and-next-steps).
Related: [TODO.md](TODO.md), [Modeling_Assumptions.md](Modeling_Assumptions.md) (M2, M3, A8, M8),
[Centralized_Controller_Plan.md](Centralized_Controller_Plan.md), [CLAUDE.md](../CLAUDE.md).

## Why we need it

The project's question is how close independent learners get to a planner that coordinates every
car. Greedy and the centralized controller were built first; this is the part being compared
against them. Each car's agent must learn, on its own, when, where and how much to charge.

"Independent" here means:
- one learner per car, with its own model and its own experience;
- each agent sees only its own car and public information (posted prices, its own schedule);
- nothing is shared between agents: no shared network, no shared data, no messages.

To any one agent, the other cars are just part of the world: a work charger is free or it isn't.

---

## Decisions

The TODO said: "Independent learners: contextual bandit (LinTS) first, then PPO
(Stable-Baselines3)", in an environment with `reset(seed)` / `step(actions)`, an observation
built from `PlanningView`, actions for where / when / how much, and a reward of money + time +
a penalty for missing the charge goal. The decisions below fill in what that left open. They were
made while building it; change any of them if the team disagrees.

| # | Question | Decision | Why |
|---|---|---|---|
| 1 | Shared or separate learners? | **One learner per car, nothing shared** | The project's premise (no shared driver data). A shared network would learn faster but would pool every driver's data |
| 2 | Which learners? | **LinTS bandit first, then PPO**, as planned | The bandit is the simplest thing that can learn and trains in seconds, so it checks the environment and reward before PPO. PPO can plan ahead and is the method in Rate et al. |
| 3 | Which PPO? | **Stable-Baselines3's PPO in its action-mask version (`MaskablePPO` from sb3-contrib)**, driven by our own loop | Standard, tested implementation. Stable-Baselines3 drives one agent in one environment, so `training.py` runs the multi-agent loop and each agent feeds its own Stable-Baselines3 buffer. Masks stop it sampling impossible actions |
| 4 | Environment interface | **PettingZoo's parallel API** (`reset(seed)`, `step(actions)` with a dict per agent), without installing PettingZoo | Standard shape for "all agents act at once", so other libraries can plug in later; no new dependency |
| 5 | How often does an agent act? | **Once per car per 15-minute step** (M2, M6) | Matches the simulation and the baselines |
| 6 | What can it do? | **6 actions**: wait, charge, and four public trips (Level 2 or DC fast, top-up or fill) | "Where" = the site, "when" = the step, "how much" = how many steps it charges, or top-up / fill at a station. A small fixed list keeps trained agents usable in any scenario |
| 7 | What does it see? | **50 numbers from its own `PlanningView`**: battery, place, schedule, own chargers, posted prices (on-peak one day ahead), free work chargers while it is at work | M2: public info only. Nothing about other drivers |
| 8 | Reward | **Money (real dollars) + value of time + penalties for the charge goal**. Plus two terms that make it learnable: energy added is valued at the driver's reference price + 2¢, and a credit for charging while short of the goal | M3 / A8. The value of time is the scenario's (`CommuteConfig.value_of_time`, default 0), the same value greedy and central use, so the comparison stays apples-to-apples. The two extra terms are explained under [Reward](#reward-rewardpy) |
| 9 | Train / test split | **Train on Oct 2024 – Jun 2026, test on Jul – Oct 2026** (whole months held out) | M8 and the TODO's example. The test weeks' prices were never seen in training |
| 10 | Episodes | **One week, starting on a random Monday in the training months, random starting charge (30–80%) per car** | Covers every season and low-battery situations. Rate et al.'s budget (~500 simulated days) is ~70 such episodes |
| 11 | Who drives in a test? | **The same drivers the agents were trained with** (saved in the checkpoint) | Each agent learned its own driver's routine and home charger. `run_greedy.py --strategy marl` therefore takes its drivers from the checkpoint; sites and dates can still be changed |
| 12 | Testing | **No exploration, no learning**: the bandit takes its best estimate, PPO its most likely action | Repeatable results |

---

## New modules

### `ev_charging/marl/observation.py`: what an agent sees and can do
`Observer.observe(ev, view)` turns one car's `PlanningView` into an `Observation`: the 50 numbers
(`OBS_NAMES`), the action mask, and what each public-trip action would book.

| Group | Numbers |
|---|---|
| Battery and driving ahead | state of charge, room to the max, kWh below the buffer, driving in the next 24 h and 48 h, **goal gap** = kWh short of (buffer + next 24 h of driving) |
| Where it is | at home / at work / driving / at a station, home charger power, holding a work charger, waiting, work-charging hours left today, a work charger is free (only while at work) |
| Time | time of day, works today, works tomorrow, hours until it leaves this place |
| Prices | on-peak now, price here, home price now and its lowest in the next 24 h, work price, **reference price** |
| Charging here this step | kWh it could add, price here minus reference price, extra dollars this step, kWh of the goal gap / buffer shortfall it would fix, whether a cheaper hour comes before it leaves, urgency |
| Public stations (Level 2, DC fast) | can go now, price, kWh and extra cost of a top-up and of a fill, kWh of the goal gap each would fix |

Reference price = the cheapest price that driver can regularly get: the lowest home price in the
next 24 hours (if they have a home charger) or the work fee (if work has chargers); with neither,
the cheapest public station. It is computed from posted prices only.

Actions and when each is possible (the mask):

| Action | Meaning | Possible when |
|---|---|---|
| 0 wait | do nothing | always |
| 1 charge | home: full power this step. Work: use a work charger (plug in, or queue if none is free) | at home with a home charger, or at work with work-charging time left; battery below the max |
| 2 / 3 Level 2 top-up / fill | drive to the public Level 2 lot now | at home, 06:00–22:00, time to be back before the next commute, at least 5 kWh to add |
| 4 / 5 DC fast top-up / fill | same, at the DC fast station | same |

A top-up is 48 hours of driving + whatever is missing below the buffer + the trip there and back
(at least 5 kWh). A fill goes to the max state of charge (80%).

### `ev_charging/marl/reward.py`: the driver reward
Per driver, per 15-minute step (dollars):

```
reward = - money paid                                        (real dollars)
         - value of time x hours on a public charging trip   (cfg.value_of_time; default 0)
         - buffer penalty x kWh below the buffer             ($1 per kWh per hour)
         - shortfall penalty x kWh the battery didn't have   ($5 per kWh)
         + (reference price + 2 cents) x kWh bought          (energy value)
         + goal credit x kWh added while short of the goal   ($0.50 per kWh)
```

The first four lines are M3 and A8. The last two are there so the agents can learn:

- **Energy value.** With "minus money" alone, the best move in any single step is to not charge;
  the cost of that shows up days later, when the battery runs low. So energy put in the battery
  is valued at the driver's reference price + 2¢. Buying at the reference price earns 2¢/kWh;
  buying at a higher price costs the difference. Over a long run every driver buys what they
  drive, so this doesn't change which plan is cheapest. It moves the feedback to the step where
  the choice was made. Side effect: agents top up to the max whenever the price is within 2¢ of
  their reference price, so they end the week fuller than greedy (which buys the minimum).
- **Goal credit.** A8's goal is "enough for the next day's driving plus the buffer". Each kWh
  added while the car is short of that earns the credit, so a short car will pay more than its
  reference price (public charging) instead of waiting until it is below the buffer.

The penalty and credit sizes are placeholders (`RewardConfig`), picked so that being below the
buffer always costs more than any charging option. Results are reported with the simulation's own
metrics (dollars, $/kWh, missed goals), never with the reward.

### `ev_charging/marl/env.py`: `ChargingEnv`
`CommuteSimulation` as a multi-agent environment:

```python
env = ChargingEnv(Scenario(cfg, drivers, starts))
obs, infos = env.reset(seed=0)
while env.agents:
    actions = {a: policy(obs[a], infos[a]["action_mask"]) for a in env.agents}
    obs, rewards, terminations, truncations, infos = env.step(actions)
result = env.result()          # the usual CommuteResult
```

Each `reset` builds a fresh simulation: same drivers and sites, a start date drawn from the
scenario's list, a random starting charge per car. One `step` is one simulation step. Episodes end
by time (truncation), so learners may count the value of the state they stopped in.

### `ev_charging/marl/lints.py`: learner 1, contextual bandit (LinTS)
For every action, a Bayesian linear model of "reward if I take this action now" as a function of
the observation. To choose, it draws a plausible reward for each possible action from its current
belief and takes the best draw (Thompson sampling), so uncertain actions get tried. After acting
it updates that action's model with the reward (recursive least squares; no neural network).
It only looks at the reward of the action itself: the 15-minute step, or the whole station trip.
It does not plan ahead.

### `ev_charging/marl/ppo.py`: learner 2, PPO
One small neural network per car (two layers of 64 units; policy and value), trained with
Stable-Baselines3's `MaskablePPO`. Rewards are summed until the car's next real decision, so steps
with nothing to decide (driving, battery full) don't fill its buffer. Every 512 decisions it runs
a PPO update. The learning rate (0.001) falls to 10% and the exploration bonus to 0 over training
so the policies settle. Discount 0.98 per decision; the day-ahead need is in the observation.
Needs `pip install -r requirements-ppo.txt` (Stable-Baselines3, sb3-contrib; installs PyTorch).

### `ev_charging/marl/training.py`: training, checkpoints, evaluation
`run_episode` runs the loop for all agents at once: every car with a real choice learns from the
reward since its last decision, then picks its next action. `save_checkpoint` / `load_checkpoint`
write one file per car plus `agents.json` (learner type, each car's driver and home charger,
observation and reward settings, days trained). `simulate` runs any strategy on the scenario's
drivers for one week, which is how trained agents and baselines are tested on the same weeks.

### `ev_charging/strategies/marl.py`: `MARLStrategy`
Puts the agents in the simulation like any other strategy. Once per step, before anything moves,
each car's agent picks its action; the simulation's questions are answered from it
(`wants_charger`: action is charge; `charge_limit_kwh`: full power or 0; `public_visit`: the
station trip; `release_charger`: on a work charger with a full battery, unplug now so the next
driver can use it). In training, the environment hands the actions in instead.

### `train_marl.py`: the runner
Trains, saves, tests on held-out weeks against the baselines, and writes `training.csv`,
`training_curve.png`, `evaluation.csv` and `checkpoint/` into the run folder.

### `scripts/sweep_marl.py`: training seeds and settings
Trains once per training seed and reports the average and spread on the test weeks; with
`--vary SETTING=V1,V2` it repeats that for other values of a setting, one setting at a time.

---

## Changes to existing modules

| File | Change |
|---|---|
| `strategies/base.py` | `Strategy.begin_step(ev, view)`: called once per car at the start of every step, before anything moves. Default does nothing; `MARLStrategy` decides there |
| `commute.py` | `CommuteSimulation.step()` and `finish()` (`run()` = `step()` until the end, then `finish()`), so the environment can run one step at a time. `PlanningView.location`, `plugged_site`, `is_waiting`, `free_chargers(site)`: the car's own situation, which the observation needs |
| `run_greedy.py` | `--strategy marl --marl-checkpoint <folder>`; scenario options moved into `add_scenario_options()` so `train_marl.py` shares them |
| `requirements.txt`, `requirements-ppo.txt` | numpy; Stable-Baselines3 and sb3-contrib in a separate file (large install, only PPO needs it) |
| `tests/test_marl.py` | 32 tests: observation and masks, reward arithmetic, environment API, actions take effect, environment and deployed strategy agree, the bandit learns, checkpoints, PPO (skipped without Stable-Baselines3), runner |

---

## How to run

```
python train_marl.py                                   # bandit, 10 drivers, 200 simulated days (~25 s)
pip install -r requirements-ppo.txt                    # once, for PPO
python train_marl.py --learner ppo                     # PPO, 2000 simulated days (~10-15 min)
python train_marl.py --sample-drivers --seed 3 --evs 12 --chargers 1 --no-home-share 0.3 --compare always,greedy,central
python train_marl.py --resume outputs/runX_train-ppo_.../checkpoint --train-days 1000    # keep training
python run_greedy.py --strategy greedy,marl --marl-checkpoint outputs/runX_train-.../checkpoint --plot
```

---

## First results (Nov 16)

These runs are from before agents freed a full work charger (added Nov 17); the Nov 17 section
below has the current numbers for the bandit.

Trained on random weeks from Oct 2024 – Jun 2026; tested on 4 held-out weeks (starting Jul 6,
Aug 10, Sep 14 and Oct 19, 2026), same drivers, starting charge 50%. "Missed goal" counts
driver-weeks that dropped below the buffer. Strategies charge different amounts (see end charge),
so compare $/kWh, waiting and missed goals, not totals.

**Scenario A, the default:** 10 drivers on the NHTS median schedule (8 with a Level 2 home
charger, 1 Level 1, 1 none), 3 work chargers. 40 driver-weeks.

| Strategy | $/kWh | Bought on-peak | Bought at work | Public kWh | Waiting hours | Missed goal | End charge |
|---|---|---|---|---|---|---|---|
| always-charge | 0.240 | 30% | 38% | 0 | 420.0 | 0/40 | 80% |
| greedy | 0.199 | 0% | 5% | 0 | 0.0 | 0/40 | 42% |
| central | 0.199 | 0% | 5% | 0 | 0.0 | 0/40 | 42% |
| **MARL bandit** (200 simulated days) | **0.201** | 0% | 9% | 0 | 0.0 | 0/40 | 80% |
| **MARL PPO** (2,000 simulated days) | **0.208** | 8% | 23% | 0 | 8.8 | 0/40 | 79% |

**Scenario B, crowded:** 12 NHTS-sampled drivers (`--sample-drivers --seed 3`; 7 Level 2, 1 Level 1,
4 with no home charger), 1 work charger. 48 driver-weeks.

| Strategy | $/kWh | Bought on-peak | Bought at work | Public kWh | Waiting hours | Missed goal | End charge |
|---|---|---|---|---|---|---|---|
| always-charge | 0.263 | 51% | 29% | 213.1 | 915.0 | 0/48 | 73% |
| greedy | 0.204 | 0% | 15% | 0 | 26.0 | 0/48 | 47% |
| central | 0.204 | 0% | 15% | 0 | 0.0 | 0/48 | 47% |
| **MARL bandit** (200 simulated days) | **0.212** | 9% | 22% | 84.3 | 206.0 | 0/48 | 75% |
| **MARL PPO** (2,000 simulated days) | **0.228** | 27% | 24% | 200.9 | 234.0 | 4/48 | 79% |

"Bought on-peak" includes work charging between 12:00 and 20:00, where the fee is flat, so it
costs the driver nothing extra there.

What these runs show (one training seed each, so treat the third decimal as noise):

- **The bandit learns the main pattern fast.** In training, on-peak buying falls from 36% to
  about 10% within 3 simulated weeks. Trained for 70 days it already buys nothing on-peak in the
  test weeks; at 200 days it is within 1% of greedy and central in scenario A, with no waiting
  and no missed goals. That is under Rate et al.'s ~500-day budget.
- **Independent agents lose a little when chargers are scarce.** In scenario B the bandit pays
  4% more per kWh than greedy and central. Its four drivers without home chargers all ask for the
  single work charger (206 hours of waiting) and fall back on public Level 2 (84 kWh at $0.39),
  where greedy and central get by without public charging. This is the coordination gap the
  project is about.
- **PPO works end to end but is not tuned yet.** It cut on-peak buying from 30% to 8% in
  scenario A and learned to avoid public stations there, but after 2,000 simulated days it is
  still behind the bandit, and in scenario B one long-commute driver (about 32 kWh per workday)
  dipped below the buffer once in each test week. Training curves are noisy; see
  `training_curve.png` in each run folder.
- **In a week where work is cheaper than home** (Jan 5, 2026, inside the training months;
  `run_greedy.py --strategy always,greedy,marl --start 2026-01-05`): greedy $0.250/kWh (all at
  work), bandit $0.265, always-charge $0.283. The bandit also tops up at home off-peak ($0.27),
  because that is within 2¢ of its reference price (the $0.25 work fee).

Run times on a 2-core machine: bandit about 25 seconds for 200 simulated days; PPO about
10–15 minutes for 2,000.

---

## Seeds, sensitivity, value of time and PPO tuning (Nov 17)

Same training and test weeks as above; `scripts/sweep_marl.py`. Agents now free a full work charger.

**Bandit, three training seeds** (200 simulated days each):

| Scenario | $/kWh, average | Spread across seeds | Public kWh | Waiting hours | Missed goal | Greedy / central |
|---|---|---|---|---|---|---|
| A, default | 0.201 | under 0.001 | 0 | 0 | 0/120 | 0.199 / 0.199 |
| B, crowded | 0.210 | 0.001 | 17 | 170 | 2/144 | 0.204 / 0.204 |

The bandit's result barely changes with the training seed. Freeing a full work charger cut
scenario B's waiting from 206 to 170 hours and public charging from 84 to 17 kWh (seed 0 before,
three-seed average after); 2 of 144 driver-weeks dipped below the buffer.

**How much the reward sizes matter** (bandit, three seeds per row, one setting changed at a time):

| Setting (default) | Value | A: $/kWh | A: missed | B: $/kWh | B: missed | B: waiting h |
|---|---|---|---|---|---|---|
| defaults | | 0.201 | 0/120 | 0.210 | 2/144 | 170 |
| goal credit ($0.50/kWh) | 0.25 | 0.201 | 0/120 | 0.209 | 2/144 | 165 |
| | 1.00 | 0.201 | 0/120 | 0.210 | 0/144 | 206 |
| buffer penalty ($1 per kWh-hour) | 0.5 | 0.201 | 0/120 | 0.211 | 1/144 | 166 |
| | 2 | 0.201 | 0/120 | 0.210 | 2/144 | 152 |
| energy margin (2¢/kWh) | 0 | 0.197 | 20/120 | 0.215 | 9/144 | 124 |
| | 5¢ | 0.205 | 0/120 | 0.212 | 0/144 | 332 |

- Halving or doubling the goal credit or the buffer penalty moves $/kWh by 0.001 or less. Those two
  sizes are not driving the results.
- The energy margin is the setting that matters. At 0 the agents have no reason to top up early:
  they pay slightly less in scenario A but miss the goal in 20 of 120 driver-weeks. At 5¢ they
  never miss, but charge at dearer times and queue more. 2¢ is a reasonable middle.

**Value of time** ($19.40/hour, `--value-of-time 19.4`, scenario B, bandit, seed 0): $0.209/kWh, no
public trips at all, 99 hours waiting, and 1 of 48 driver-weeks below the buffer. The time cost
of a trip now outweighs the goal credit, and the bandit doesn't look far enough ahead to see the
buffer penalty coming. Greedy with the same value switches from Level 2 to DC fast
([Centralized_Controller_Plan.md](Centralized_Controller_Plan.md)).

**PPO: training seeds and tuning.**

| Run | $/kWh | Public kWh | Waiting hours | Missed goal |
|---|---|---|---|---|
| Scenario A, 3 training seeds, 2,000 days, update every 256 decisions | 0.220 average (0.210, 0.213, 0.235) | 102 average | 2 | 0/120 |
| Crowded*, 2,000 days, update every 256 decisions | 0.229 | 195 | 478 | 0/48 |
| Crowded*, 4,000 days | 0.218 | 0 | 466 | 0/48 |
| Crowded*, 2,000 days, update every 512 decisions | 0.215 | 21 | 377 | 0/48 |

*Tuning runs used a different driver sample from scenario B (12 NHTS drivers, `--seed 7`, 1 work
charger, 30% without a home charger; training seed 3). On it greedy pays $0.206 and waits 45 hours.

- **PPO depends heavily on the training seed**: $0.210 to $0.235 across three seeds in scenario A
  (spread 0.014, against under 0.001 for the bandit). The seed-0 run differs from Nov 16's $0.208
  only in that agents now free a full charger, which shows how unstable it still is.
- **Bigger updates help more than longer training**: updating every 512 decisions instead of 256
  did better in 2,000 days than doubling the training to 4,000. `n_steps=512` is now the default
  in `marl/ppo.py`.
- **PPO is still behind the bandit and the baselines** in every run, and it leans on public
  charging in some seeds. It does keep the charge goal (no missed driver-weeks in these runs).
  Closing the gap is an open item (TODO section 11).

---

## Limits and next steps

- **Fixed fees are not in the reward** (since Nov 30, when the home Level 2 charger's daily fee and
  public stations' daily fee shares landed in drivers' totals). The home fee doesn't depend on the
  agent, and the station share is settled a day later; greedy and central ignore both too. The
  station share can make a lone public visit dearer than its posted price.

- **Agents fill up, greedy buys the minimum.** Because of the energy value, agents end the week
  near 80% and greedy / central near 45%. Compare $/kWh, waiting and missed goals, not totals.
  Setting `--energy-margin` to 0 removes the top-up habit but also most of the learning signal.
- **The bandit doesn't plan.** It reacts to the current step (and, for a station trip, the trip).
  Looking ahead comes only from the observation (driving in the next 24 / 48 hours, goal gap).
- **PPO is behind the bandit**, and tuning so far hasn't closed the gap (see the Nov 17 section).
  Defaults in `marl/ppo.py` came from short trials (learning rate 0.001 learned faster than
  0.0003; discount 0.98 was steadier than 0.95 or 0.995).
- **Queueing at work.** An agent that wants a work charger asks every step, and waiting costs it
  nothing (the driver is at work). Since Nov 17 it frees the charger once its battery is full,
  which cut waiting, but nothing coordinates whose turn it is.
- **The bandit doesn't trade time against the buffer.** With a $19.40 value of time it stops
  making public trips even when it should (one driver-week below the buffer in the crowded test).
- **Reward sizes** are still judgment calls, but the results depend little on the goal credit and
  the buffer penalty; the energy margin matters (see the Nov 17 section).
- **Everyone learns at once.** Each agent's world changes as the others learn (a work charger
  that used to be free gets taken). The bandit has a `forget` setting for this; it is off.
- **Each agent is tied to its driver.** A new driver means training a new agent. The observation
  is general (it includes the home charger and the schedule ahead), so a shared starting point
  for new drivers is possible later, but that would share data between drivers.
- **Four test weeks.** Run `--test-weeks 0` (all 16 test weeks) before quoting final numbers. Stress weeks (July 2025, March 2026, January
  2026) are inside the training months; run them with `run_greedy.py --strategy marl`.
- **Not built:** learning station agents (TODO section 9), grid caps (section 10).
