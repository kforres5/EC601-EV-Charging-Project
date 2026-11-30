"""Driver reward (assumptions M3, A8): what one driver's agent is trained on.

Each 15-minute step, for each driver:

    reward = - money paid
             - value of time x hours on a public charging trip
             - buffer penalty x kWh below the buffer        (charge goal, A8)
             - shortfall penalty x kWh the battery didn't have for driving
             + value of the energy added                    (see below)
             + goal credit x kWh added while short of the goal

The first four lines are the objective in Modeling_Assumptions.md: money + time,
with a penalty for missing the charge goal. "Money" is what the driver pays for
energy. Fixed fees (the home Level 2 charger's daily network + maintenance fee, a
share of public stations' daily fees) are left out: the home fee is the same
whatever the agent does, and the station share is settled a day later, so it
would only add noise. Greedy and central ignore them too. The last two make it learnable:

  - Energy value. With "minus money paid" alone, the best move in any one step
    is not to charge, and the cost of that only shows up days later. So energy
    put in the battery is valued at the driver's reference price (the cheapest
    price they can regularly get: home off-peak or the work fee) plus a small
    margin. Paying the reference price earns the margin; paying more costs the
    difference. Over a long run every driver buys what they drive, so this
    doesn't change which plan is cheapest; it only moves the feedback to the
    step where the choice was made.
  - Goal credit. A8's goal is "enough for the next day's driving plus the
    buffer". Each kWh added while the car is short of that earns the credit, so
    a short car will pay more than its reference price (public charging) rather
    than wait until it is below the buffer.

Money is always the real money. Results are still reported with the simulation's
own metrics (dollars, $/kWh, missed goals), never with this reward.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class RewardConfig:
    # $/hour of the driver's time on a public charging trip (driving there and back,
    # waiting, charging). None = each driver's own value (DriverProfile.value_of_time_per_hour,
    # else CommuteConfig.value_of_time), the same value greedy and the centralized controller use (A7).
    value_of_time: float | None = None
    # $ per kWh below the buffer, per hour spent there (A8). PLACEHOLDER: tuned so
    # that being below the buffer for a workday costs more than any charging option.
    buffer_penalty: float = 1.0
    # $ per kWh of driving the battery didn't have (the car ran flat). PLACEHOLDER.
    shortfall_penalty: float = 5.0
    # $ per kWh added while short of the goal (buffer + next 24 h of driving). PLACEHOLDER:
    # must be more than public price minus reference price (DC fast $0.485 - $0.17).
    goal_credit: float = 0.5
    # Energy added is valued at the driver's reference price + this margin ($/kWh).
    # None = don't value energy at all (the plain "minus money" reward).
    energy_margin: float | None = 0.02

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StepOutcome:
    """What happened to one car during one step (measured by the environment)."""
    paid: float                 # $ for energy (fixed fees left out: they don't depend on actions)
    grid_kwh: float             # kWh bought (grid side)
    stored_kwh: float           # kWh added to the battery
    trip_hours: float           # hours on a public charging trip
    below_buffer_kwh: float     # kWh below the buffer at the end of the step
    shortfall_kwh: float        # driving energy the battery didn't have
    gap_before_kwh: float       # kWh short of the goal at the start of the step
    ref_price: float            # the driver's reference price at the start of the step
    step_hours: float
    value_of_time: float = 0.0  # this driver's $/hour (used when RewardConfig.value_of_time is None)


def reward_parts(o: StepOutcome, cfg: RewardConfig) -> dict[str, float]:
    """The reward's pieces, in dollars (positive = good). Their sum is the reward."""
    energy = 0.0
    if cfg.energy_margin is not None:
        energy = (o.ref_price + cfg.energy_margin) * o.grid_kwh
    return {
        "money": -o.paid,
        "time": -(cfg.value_of_time if cfg.value_of_time is not None else o.value_of_time) * o.trip_hours,
        "buffer": -cfg.buffer_penalty * o.below_buffer_kwh * o.step_hours,
        "shortfall": -cfg.shortfall_penalty * o.shortfall_kwh,
        "energy_value": energy,
        "goal_credit": cfg.goal_credit * min(o.stored_kwh, o.gap_before_kwh),
    }


def reward(o: StepOutcome, cfg: RewardConfig) -> float:
    return sum(reward_parts(o, cfg).values())
