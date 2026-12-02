# MARL vs the centralized controller: results

Dec 2, 2026. Replaces the Nov 30 results (one driver sample, summer and fall test weeks only, one PPO seed).

**Answer.** Independent MARL agents come within about 2.5% of the central controller when work chargers are
plentiful, 4–5% when one work charger is shared at the normal $0.25/kWh, and 25–33% behind when that one
charger is cheap ($0.10/kWh). In that last case a quarter of the bandit's driver-weeks drop below the 20%
charge buffer and some batteries run empty, while central misses none. The gap comes from coordination: the
agents queue for the scarce charger while central rotates cars through it with no waiting. Neither a 5x
stronger buffer penalty nor letting agents see the queue closes it. How large the gap is depends a lot on the
drivers: with two other samples of 12 NHTS drivers, the Cheap-work gap is 45% and 66%. On average the bandit
beats PPO in every scenario, and it misses the charge goal less often.

All numbers: `outputs/pushback/rows` (re-made by the commands at the end), summarized in
`team_notes/figures/summary.csv`.

---

## 1. Setup

**Test data: whole held-out months from every season.** Six months are held out, about 24% of the
Oct 2024 – Oct 2026 price data: Jan 2025, Jul 2025, Jan 2026, Apr 2026, Jul 2026 and Oct 2026. Every whole
Monday-to-Sunday week inside them is a test week (18 weeks, 3 per month). Training uses the 78 weeks that don't
touch a held-out month, so no training week shares a month's off-peak price with a test week. Weeks that
straddle a held-out month are used for neither.

| Scenario | Drivers | Without home charger | Work chargers | Work price |
|---|---|---|---|---|
| Default | 10, NHTS median schedule | 10% | 3 | $0.25/kWh |
| Crowded | 12 sampled NHTS drivers (sample 3) | 30% | 1 | $0.25/kWh |
| Cheap work | same as Crowded | 30% | 1 | $0.10/kWh |

Also run: Crowded and Cheap work with two other driver samples (4 and 5), and with 2 and 3 work chargers.
Drivers make NHTS evening and weekend trips (errands on), public stations are Boston-based, and stops on the
way home are allowed for every strategy.

| Strategy | Training |
|---|---|
| Always charge, Greedy, Central (one MILP for the fleet, 1% optimality gap, 15 s per solve) | none |
| Bandit (LinTS), one agent per car | 1,092 simulated days: every training week twice, in shuffled order; 3 training seeds |
| PPO, one network per car | 2,002 simulated days, same order of weeks; 3 training seeds |

Every strategy runs the same 18 test weeks with the same drivers, prices and 50% starting charge.

**Cost to drive.** MARL agents end the week near 75% charge, central and greedy near 40%, so they buy different
amounts of energy. The energy left in the battery (end minus start) is valued at central's price in the same
week and taken out of both cost and kWh; what remains is the price of the energy used for driving. Each week is
compared with central's same week (paired), then the gaps are averaged over the 18 weeks (± = standard
deviation across weeks).

---

## 2. Cost

![Gap to central by scenario](figures/fig_gap_main.png)

| Scenario | Greedy | Bandit (seeds 0, 1, 2) | PPO (seeds 0, 1, 2) | Always charge |
|---|---|---|---|---|
| Default | 0.0% | +2.5%, +2.5%, +2.5% | +7.0%, +5.1%, +5.0% | +27.8% |
| Crowded | +1.9% | +4.0%, +5.1%, +4.8% | +10.4%, +10.5%, +8.2% | +36.4% |
| Cheap work | +19.5% | +26.1%, +33.0%, +25.2% | +39.9%, +27.4%, +24.9% | +102.6% |

| Scenario | $/kWh bought: central / greedy / bandit / PPO | Cost to drive per driver-week: central / bandit | End-of-week charge: central / bandit |
|---|---|---|---|
| Default | 0.210 / 0.211 / 0.219 / 0.222–0.225 | $10.08 / $10.35 | 38% / 78% |
| Crowded | 0.220 / 0.224 / 0.228–0.230 / 0.235–0.239 | $14.01 / $14.58–14.74 | 44% / 73% |
| Cheap work | 0.137 / 0.172 / 0.172–0.182 / 0.172–0.191 | $8.64 / $10.60–11.44 | 34% / 46–49% |

- In Default the three bandit seeds end up with identical test results: they train on different random
  draws but settle on the same choices.
- In Cheap work, greedy (+19.5%) also beats the bandit: with one cheap charger, planning the cheapest slots
  per car and replanning when blocked does better than what the agents learn.

### By season

![Gap to central by season](figures/fig_gap_by_season.png)

The test months now include winter, and that is where MARL is furthest behind in Default: +5.1% in January
against +0.9–1.9% the rest of the year. In January work charging ($0.25/kWh) is the cheaper option, so central
puts 90% of the energy on the work chargers (greedy 100%), but the bandit only 35% and PPO 26% (seed 0). The agents learned "charge at home off-peak" from the other months and don't switch when winter prices
flip. In Crowded the gap is about the same in every season (bandit +3.8% to +5.1%); in Cheap work it is
largest in January (+32.1%) and July (+28.8%).

---

## 3. Charge goal

![Charge goal](figures/fig_charge_goal.png)

| Scenario | Strategy | Driver-weeks below buffer | Trips ending below buffer | Hours below buffer | Energy short, kWh | Lowest charge |
|---|---|---|---|---|---|---|
| Default | every strategy | 0/180 | 0 | 0 | 0 | 20% or more |
| Crowded | Central | 0/216 | 0/2,800 | 0 | 0 | 20% |
| Crowded | Greedy | 9/216 | 40/2,853 | 5 | 0 | 18% |
| Crowded | Bandit (3 seeds) | 4–5/216 | 8–11 | 9–88 | 5–21 | 0% |
| Crowded | PPO (3 seeds) | 18–26/216 | 24–68 | 26–698 | 7–155 | 0% |
| Cheap work | Central | 0/216 | 0/2,805 | 0 | 0 | 21% |
| Cheap work | Greedy | 28/216 | 132/2,939 | 22 | 0 | 11% |
| Cheap work | Bandit (3 seeds) | 48–60/216 | 132–197 | 682–2,128 | 66–224 | 0% |
| Cheap work | PPO (3 seeds) | 79–86/216 | 197–273 | 1,297–2,551 | 52–345 | 0% |

Greedy's misses are short dips (22 hours in total over 216 driver-weeks); MARL's last for hours and run some
batteries empty. In Cheap work the bandit misses most in January (69 of 216 seed-driver-weeks) and July (54 of
216). Always charge misses almost nothing because it fills to 80% whenever it can, at a much higher price.

---

## 4. Why MARL falls behind: the shared charger

![Cars waiting for the work charger](figures/fig_work_queue.png)

| Scenario | Strategy | Waiting for a work charger, car-hours | Work charger busy, weekdays 7:00–19:00 | Energy from work / public | Public visits (on the way home) |
|---|---|---|---|---|---|
| Crowded | Central | 0 | 44% | 29% / 0.6% | 6 (6) |
| Crowded | Greedy | 930 | 52% | 27% / 3.3% | 44 (30) |
| Crowded | Bandit (3 seeds) | 1,149–1,267 | 59–63% | 26–27% / 1.6–2.4% | 10–16 (6–9) |
| Crowded | PPO (3 seeds) | 902–1,062 | 63–68% | 24–26% / 0–1.7% | 0–29 (0–20) |
| Cheap work | Central | 0 | 85% | 69% / 0.9% | 12 (12) |
| Cheap work | Greedy | 2,586 | 87% | 53% / 8.6% | 115 (85) |
| Cheap work | Bandit (3 seeds) | 2,574–2,775 | 86–93% | 61–62% / 0.1–5.0% | 2–29 (2) |
| Cheap work | PPO (3 seeds) | 2,414–3,144 | 88–90% | 51–61% / 0.1–5.8% | 2–30 (0–24) |

The charger is about equally busy under every strategy in Cheap work (85–93%), so the difference is who gets it
and when. Central schedules each car's session, so no car queues and the cars that would run low get charged in
time. Under first come, first served, 3–5 cars stand in line all morning, and the agents rarely give up and pay
$0.39/kWh at a public station instead (the bandit made only 2–29 public visits in 18 weeks, against central's 12
and greedy's 115). In the Nov 30 per-driver check, most of the bandit's hours below the buffer belonged to the
drivers without a home charger. Waiting costs the driver no time (they are at
work); the cost is the charge they don't get.

---

## 5. Ablations: is it the agents' design?

Two changes that could plausibly fix the Cheap-work failure, each trained with 3 seeds:
**5x buffer penalty** (`--buffer-penalty 5`, $5 per kWh-hour below the buffer instead of $1) and
**sees the queue** (`--show-queue`: a new observation, the number of other cars waiting for a work charger,
visible while the car is at work).

![Ablations](figures/fig_ablations.png)

| Scenario | Variant | Gap to central (seeds) | Driver-weeks below buffer | Hours below buffer |
|---|---|---|---|---|
| Crowded | Bandit | +4.0%, +5.1%, +4.8% | 5, 4, 5 /216 | 9, 28, 88 |
| Crowded | 5x buffer penalty | +3.0%, +3.6%, +3.3% | 1, 3, 3 /216 | 1, 8, 7 |
| Crowded | Sees the queue | +4.0%, +3.8%, +4.7% | 3, 1, 5 /216 | 74, 6, 17 |
| Cheap work | Bandit | +26.1%, +33.0%, +25.2% | 60, 48, 60 /216 | 2,128, 682, 2,068 |
| Cheap work | 5x buffer penalty | +30.4%, +26.6%, +32.9% | 56, 55, 58 /216 | 1,354, 1,518, 1,068 |
| Cheap work | Sees the queue | +25.9%, +36.2%, +25.2% | 58, 62, 60 /216 | 2,016, 868, 2,242 |

The stronger penalty helps a little in Crowded (about 1.3 points cheaper, fewer misses) and cuts the hours below
the buffer in Cheap work for two of three seeds, but it doesn't change how often drivers drop below it or the cost
gap. Seeing the queue changes nothing measurable. So the Cheap-work gap is not fixed by the two obvious design
changes. It looks like a limit of independent agents that can't agree on turns, at least for agents of this kind
(one linear bandit or small network per car, no communication).

---

## 6. Other driver samples

![Gap to central for three driver samples](figures/fig_driver_samples.png)

| Scenario | Driver sample | Greedy | Bandit (3 seeds) | Bandit driver-weeks below buffer | Greedy driver-weeks below buffer |
|---|---|---|---|---|---|
| Crowded | 3 (main) | +1.9% | +4.0% to +5.1% | 4–5/216 | 9/216 |
| Crowded | 4 | +2.9% | +4.2% to +4.5% | 0–3/216 | 19/216 |
| Crowded | 5 | +0.6% | +22.3% to +30.6% | 0/216 | 8/216 |
| Cheap work | 3 (main) | +19.5% | +25.2% to +33.0% | 48–60/216 | 28/216 |
| Cheap work | 4 | +28.5% | +42.5% to +47.9% | 48–50/216 | 62/216 |
| Cheap work | 5 | +15.2% | +65.1% to +66.9% | 9–22/216 | 16/216 |

The main conclusion holds for every sample: close to central in Crowded for two of three samples, far behind in
Cheap work for all three. But the size of the gap depends on who the drivers are, so quote ranges, not one
number. With sample 5 the bandit falls far behind even in Crowded (+22–31%), with no missed goals: its agents
make 103–148 public charging trips in 18 weeks (16% of their energy at $0.39–0.485/kWh), against central's 0.
Why this sample's agents overuse public charging hasn't been looked into yet.

Central missed the goal once in all these runs (1/216, Cheap work sample 5).

---

## 7. Number of work chargers

![Gap to central by number of work chargers](figures/fig_charger_sweep.png)

| Work price | Work chargers | Greedy | Bandit (3 seeds, mean) | Bandit driver-weeks below buffer |
|---|---|---|---|---|
| $0.25 | 1 | +1.9% | +4.6% | 4–5/216 |
| $0.25 | 2 | +0.4% | +3.1% | 0–3/216 |
| $0.25 | 3 | +0.1% | +2.7% | 0–2/216 |
| $0.10 | 1 | +19.5% | +28.1% | 48–60/216 |
| $0.10 | 2 | +13.1% | +26.6% | 21–24/216 |
| $0.10 | 3 | +5.1% | +9.0% | 12/216 |

(12 drivers, sample 3, 30% without a home charger.) At the normal work price the number of chargers barely
matters: the bandit stays 3–5% behind central. With cheap work charging, coordination pays until there are about
as many chargers as drivers who want them: the bandit's gap stays above 25% with 2 chargers and drops to 9% with 3.
Greedy follows the same shape, a few points lower.

---

## 8. Limitations

- **Driver samples matter.** Three samples of 12 drivers give Cheap-work gaps of 25–67%. Use ranges in the
  presentation and say they come from 3 driver samples.
- **The reference price for leftover energy** is central's price in the same week. Pooling it over all test
  weeks instead would mix January prices into April weeks and make the bandit look up to 7% better than central
  in spring and fall, an artifact; the same-week reference avoids it.
- **Central is a strong reference, not a proven optimum**: 1% optimality gap, 15 s per solve, re-plans daily
  with posted prices only.
- **Value of time is $0** in every run. With $19.40/h, public trips and waiting would cost more; not re-run here.
- **Three training seeds per learner.** The bandit's seeds agree closely except in Cheap work (+25% to +33%).
- **Earlier PPO results** (Nov 16–30) were trained in resumed pieces that restarted PPO's learning-rate and
  exploration schedule each time. Fixed now (`train_marl.py --total-days`); the PPO numbers here use it.

---

## 9. Reproducing

```
python scripts/run_pushback_experiments.py --budget 160    # repeat until it prints ALL DONE (a few hours of CPU)
python scripts/run_pushback_experiments.py --status
python scripts/marl_report.py --rows outputs/pushback/rows --out team_notes/figures
```

`run_pushback_experiments.py` lists every run (scenarios, variants, seeds). It runs in short pieces so it works
where commands are time-limited; on a normal machine `--budget 100000` runs it all at once. New options used:
`train_marl.py --test-months, --cycle-weeks, --show-queue, --max-seconds, --total-days` and
`scripts/marl_results.py`. Trained agents are in `outputs/pushback/ckpt/` (git-ignored).
