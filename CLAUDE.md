# CLAUDE.md: context for anyone (human or Claude) picking up this project

EC601 team project (Boston University, Fall 2026): **decentralized EV charging with independent
multi-agent reinforcement learning (MARL)**, compared against greedy (the simplest baseline) and
centralized baselines, in a Python simulation priced with real Eversource Connecticut data.

Team: Nuo Lin, Kathryn Forrest, Lidia Berhe. Repo: `kforres5/EC601-EV-Charging-Project`.
Status, Nov 30 2026 (`main`): simulation, pricing, greedy and centralized baselines built and
compared (first sweep done); independent MARL agents (bandit and PPO), their environment and reward
built, with results over several training seeds; value of time per driver and a system-cost
objective; network + maintenance fees, site grid caps, a fixed-TOU home price mode (Kathryn,
Nov 17-18). PPO still behind the bandit; station pricing, the home transformer cap and
experiments left.
See `team_notes/TODO.md` (organized by module) and the status-colored UML diagram
`resources/decentralized_ev_charging_module_UML.drawio`.

---

## Goal and framing

- **Mission:** help EV owners cut charging cost by letting each car's agent decide when, where and
  how much to charge, learning on its own with only public information (no shared driver data).
- **Question:** how close do independent learners get to a centralized optimizer with full
  information, and how do both compare with simple rules (greedy, plus always-charge as an uncontrolled reference)?
- **Key papers:** Rate et al. 2026, *Independent MARL for EV fleets* (arXiv:2606.31347; source of
  the greedy baseline and the ~500-simulated-day PPO training budget); Park & Moon 2022;
  Cakil & Aksoy 2025. Shadow peaks under time-of-use pricing: Bailey et al. (NBER w32886, 2024).
- **Framing:** prices are Eversource **Connecticut** time-of-use (Variable Peak Pricing). Describe
  results as "Eversource CT time-of-use customers"; Massachusetts residential supply is flat.

---

## Repo map

```
ev_charging/
  config.py        every tunable assumption: ScenarioConfig (one hub), CommuteConfig,
                   WorkHubConfig, HomeChargingConfig, PublicStationConfig, PeakWindow
  pricing.py       Eversource supply price schedules (+ delivery via DeliveredPriceSchedule)
  tariffs.py       Rates 7/27/30/35 and EV-L, SiteMeter -> MonthlyBill, public prices
  vehicle.py       Honda Prologue specs and DC charging curve
  nhts.py          sample real NHTS 2022 commuter schedules
  driver.py        DriverProfile (weekday routine + errands), Location
  errands.py       NHTS 2022 evening / weekend car trips per driver (on by default)
  itinerary.py     routine + detours to public stations (Visit)
  ev.py            EV: battery, SOC, driving, charge_capacity_kwh (AC limit / DC curve)
  station.py       ChargingStation / Charger (first come, first served)
  sites.py         Site = chargers + prices + meter; home / work / public builders
  commute.py       CommuteSimulation (home + work + public), PlanningView, FleetView, results
  central_controller.py   CentralController: one MILP for the fleet (scipy.optimize.milp / HiGHS)
  simulation.py    Simulation: the earlier single-hub harness (still used by 3 runners)
  strategies/      base.py (Strategy interface, AlwaysCharge), greedy.py (Greedy),
                   centralized.py (CentralizedStrategy: each car follows the controller's plan),
                   marl.py (MARLStrategy: each car follows its own learning agent)
  marl/            independent MARL agents: observation.py (what an agent sees, 6 actions + mask),
                   reward.py (driver reward), env.py (ChargingEnv: reset / step), lints.py (bandit),
                   ppo.py (PPO, Stable-Baselines3), training.py (training loop, checkpoints, evaluation)
  recorder.py      per-step timeline; metrics.py: single-hub results
  run_output.py    one folder per run: outputs/runX_[parameters]/
  viz/             dashboards and animations (single hub and commute)
run_greedy.py      main runner: compare always / greedy / central / marl, home + work + public
train_marl.py      train the MARL agents, save a checkpoint, test on held-out weeks vs the baselines
run_commute.py, run_fleet_demo.py, run_single_ev.py   single-hub runners
scripts/           build_nhts_commuters.py, build_nhts_errands.py, build_boston_stations.py,
                   make_pricing_diagram.py, make_uml_diagram.py,
                   sweep_central_vs_greedy.py and sweep_marl.py (training seeds, settings; each
                   writes sweep.csv into a run folder)
dataset/           see dataset/Data_info.md; derived/nhts_commuters.csv is generated
team_notes/        TODO.md, Modeling_Assumptions.md, Centralized_Controller_Plan.md,
                   MARL_Agent_Plan.md, TEAM.md, SPRINT1.md
resources/         UML (.drawio + PNG), pricing_data_flow (.svg + PNG)
tests/             pytest; tests/helpers.py pins round-number configs
```

---

## How to run

```
pip install -r requirements.txt          # pytest, matplotlib, scipy, numpy
pip install -r requirements-ppo.txt      # only for PPO: Stable-Baselines3 + sb3-contrib (brings PyTorch)
python -m pytest                         # 213 tests (2 PPO tests skip without Stable-Baselines3); keep them passing
python run_greedy.py                     # always vs greedy: 10 drivers, 3 work chargers, 1 week of July 2025
python run_greedy.py --strategy all      # + the centralized controller (solves take seconds)
python run_greedy.py --strategy greedy,central --start 2026-01-05 --chargers 2 --no-home-share 0.3
python run_greedy.py --start 2026-01-05 --plot      # winter, with dashboards
python run_greedy.py --animate --anim-days 3        # GIF: home, road, work, public stations
python run_greedy.py --strategy all --sample-drivers --seed 3 --evs 12 --chargers 1 --no-home-share 0.3 --days 14
python run_greedy.py --strategy greedy,central --work-price 0 --chargers 1 --evs 12 --no-home-share 0.3 --sample-drivers --seed 3
python scripts/sweep_central_vs_greedy.py   # when does central beat greedy on price? (~10 min)
python train_marl.py                     # MARL bandit agents: train 200 simulated days (~25 s), test vs always/greedy
python train_marl.py --learner ppo       # MARL PPO agents: 2000 simulated days (~10-15 min)
python train_marl.py --sample-drivers --seed 3 --evs 12 --chargers 1 --no-home-share 0.3 --compare always,greedy,central
python train_marl.py --test-months 2025-01,2025-07,2026-01,2026-04,2026-07,2026-10 --test-weeks 0 --cycle-weeks --train-days 1092   # season hold-out split
python scripts/run_pushback_experiments.py --budget 160   # all Dec 2 results runs, resumable; then scripts/marl_report.py
python run_greedy.py --strategy greedy,marl --marl-checkpoint outputs/runX_train-.../checkpoint --plot
python scripts/sweep_marl.py --seeds 0,1,2 --vary goal_credit=0.25,1 --vary energy_margin=0,0.05   # seeds + sensitivity
python run_greedy.py --strategy all --value-of-time 19.4      # every strategy counts drivers' time on public trips
python run_greedy.py --strategy always,greedy --no-errands   # plain commute, no NHTS evening/weekend trips
python run_greedy.py --strategy central --central-objective system   # minimize bills incl. demand charges (slow)
python run_commute.py --sample-drivers --region new-england          # single-hub runner
python scripts/make_uml_diagram.py       # regenerate the UML (also recounts TODO.md progress)
```

Every run writes `outputs/runX_[parameters]/` (git-ignored): `summary.txt` (printed output),
`params.json` (options + exact command) and any charts. X counts up across all runners; the name
holds the runner's main settings plus every option changed from its default.

---

## How the simulation works (CommuteSimulation)

15-minute steps. Each driver follows a weekday routine (home -> commute -> work -> commute -> home;
plus real NHTS evening and weekend car trips, parked away with no charger; `--no-errands` drops
them) and may go to a public station from home or stop at one on the way home from work or a trip.

Step order: start `begin_step()` for every car (MARL agents decide here) -> 0 public visits
(leave station when done / head out) -> 1 unplug cars that left ->
2 work rules (4 h/day limit, move-your-car 60 min after charging stops) -> 3 plug in (home always;
work asks the strategy; no free charger = wait) -> 4 charge (strategy picks kWh; at a station the
visit's target) -> 5 drive (battery drains; trip and buffer metrics).

Strategy interface (`strategies/base.py`): `decide()` (single hub), `wants_charger()` (at work),
`charge_limit_kwh()` (plugged in), `public_visit()` (at home, or in the last step at work or on
a trip: go to a station?),
`release_charger()` (free a work charger now?), `begin_step()` (once per car at the start of
every step). A decentralized strategy only
sees `PlanningView`: own SOC, schedule, home charger, posted prices (on-peak one day ahead),
own work limits. New strategies plug in here. A random baseline was dropped (Nov 11): greedy is the simplest baseline.

- **AlwaysCharge** (uncontrolled): plug in whenever possible, full power to 80%; if home can't
  cover the next 24 h + buffer, fill up at the fastest public station.
- **Central** (`CentralController` + `CentralizedStrategy`): every car shares one controller,
  which sees the whole fleet (`FleetView`) but only posted prices, and solves one MILP over 96 h
  (home, work sessions, public stops on the way home from work or a trip, where a car may wait
  its turn; trips from home only with `--central-home-visits`; minimizes what drivers pay + a big penalty below the
  buffer; `objective="system"` minimizes the electricity bills incl. sites' demand charges instead). Re-plans at midnight or when any car drifts from the plan. Speed: public stations are
  offered only to cars that need them; yes/no choices are exact for 48 h, relaxed after.
  Details: `team_notes/Centralized_Controller_Plan.md`. All cars in a run must use it.
- **MARL** (`MARLStrategy` + `marl/`): one learning agent per car, nothing shared. Each step an
  agent sees 50 numbers built from its own `PlanningView` and picks one of 6 actions (wait,
  charge, public Level 2 / DC fast top-up or fill; a mask says which are possible). Learners:
  a contextual bandit (LinTS: learns in days, doesn't plan ahead) and PPO (Stable-Baselines3
  `MaskablePPO`, one network per car). Reward: real money + value of time + penalties for the
  charge goal, plus an energy value (reference price + 2 cents) and a goal credit so
  it can learn; agents therefore top up to 80% when the price is near their cheapest. Trained
  on random weeks of Oct 2024 - Jun 2026, tested on Jul - Oct 2026. A checkpoint stores the
  agents and their drivers; `run_greedy.py --strategy marl` uses those drivers.
  Details: `team_notes/MARL_Agent_Plan.md`.
- **Greedy:** plans 96 h ahead (so a Friday-midnight plan sees Monday), buys the cheapest
  home/work slots that keep SOC >= 20%, never above target, replans when blocked or off plan;
  books the cheapest public station that covers the next 24 h of shortfall.

---

## Key modeling decisions (and sources)

| Topic | Decision | Source / reason |
|---|---|---|
| Vehicle | Honda Prologue: 91 kWh usable, 0.34 kWh/mi, 11.5 kW AC, 155 kW DC with curve | `dataset/honda_prologue_*.csv` |
| Driver default | at work 7:45-16:30, 10.5 mi / 25 min each way | weighted medians, 2022 NHTS drive-alone commuters (1,626) |
| Peak window | weekdays 12:00-20:00; weekends off-peak | Eversource / EnergizeCT (Rate 7, Rate 27) |
| Supply prices | daily on-peak, monthly off-peak, Oct 2024 - Oct 2026 | Eversource VPP history CSV |
| Home price | residential supply + Rate 7 delivery, pass-through | home bills not modelled (household pays anyway) |
| Home chargers | L2 7.2 kW 84% / L1 1.4 kW 16%; **10% have none** | J.D. Power 2024; NREL 2030 National Charging Network (90% home access, 85-98% sensitivity); surveys 5.8% (Plug In America 2025) to 14% (ChargeLab 2024) |
| Work | flat **$0.25/kWh**, **4 h/day** plugged in, move car 60 min after charging stops; site on small C&I supply + Rate 27 | between home off-peak and public L2; BU/WPI 4 h limits |
| Public | L2 lot 4 x 7.2 kW $0.39, DC fast 4 x 150 kW $0.485; max stay 4 h / 45 min; from home (L2 0.34 mi / 2 min, DC fast 1.06 mi / 6 min each way) or a stop on the way home from work (+0.2 mi / 1 min), 06:00-22:00 | `charger_prices_summary.csv`; Palo Alto sessions (84% end within 4 h, median 2.3 h); Boston AFDC stations, median site 4 ports (`scripts/build_boston_stations.py`) |
| Site bills | supply + delivery + demand (15-min peak) + customer charge (prorated); public L2 Rate 27, DC fast Rate EV-L | Eversource CT rate summary, Rate EV-L tariff |
| Charge goal | SOC never below **20%** buffer (enough for the driving ahead + 20%) | assumption A8 |
| Value of time | $/hour on public trips: `DriverProfile.value_of_time_per_hour`, else the fleet's `CommuteConfig.value_of_time`; every strategy uses it; **default 0**, suggested $19.40 | A7; USDOT Benefit-Cost Analysis Guidance 2025, Table A-2 |
| Network + maintenance | $850/yr per L2 or AC charger ($1,700 per 2 ports); home L2: daily fee to the owner; work: paid by the hub; public: owed by the station, each day's fee split among that day's users; DC fast 0 (no figure yet) | MA EVICC example (M4) |
| Grid cap | optional `p_max_kw` per work / public site; over it, power is shared in proportion | A4 |
| Home price mode | `variable` (daily on-peak, monthly off-peak) or `fixed_tou` (6-month block averages) | Modeling_Assumptions A2 |
| Holidays | weekday peak window; the posted price, or the last earlier weekday's if the CSV has no row (`holiday_prices="posted"`) | team decision Nov 30 |
| Large C&I / Last Resort window | 12:00-20:00 standard time, 13:00-21:00 daylight time (`LARGE_CI_PEAK`) | Eversource CT Rates 56/58 |
| Errands | **on by default** (`--no-errands` to drop): each driver draws a real NHTS 2022 evening / Saturday / Sunday per date | `dataset/derived/nhts_errand_days.csv` (M1) |
| Large C&I rates | Rate 35 stands in for large C&I / Last Resort delivery | open item |

Full reasoning: `team_notes/Modeling_Assumptions.md` (A1-A9, M1-M8). Data notes: `dataset/Data_info.md`.

---

## Results so far (for context, not final)

**Latest (Dec 2): `team_notes/MARL_Results.md`** (season hold-out test months, 3 training seeds, 3 driver
samples, ablations, charger sweep; re-run with `scripts/run_pushback_experiments.py`). It supersedes the MARL
numbers below.

- July 2025 week, 10 drivers: greedy pays ~$0.20/kWh vs ~$0.25 always-charge; greedy 0% on-peak,
  always-charge starts home charging at 17:00 (on-peak). No missed goals.
- January 2026: home off-peak (~$0.27 incl. delivery) costs more than the $0.25 work fee, so greedy
  moves ~70% of charging to work.
- Crowded (30% no home charger, 1 work charger): drivers use public charging; greedy picks L2,
  always-charge picks DC fast. One greedy driver still dips below 20% when the work charger is
  taken (it can only go public from home).
- Centralized (Nov 11): same $/kWh as greedy when chargers aren't scarce (same prices), but it
  removes waiting. January, 10 drivers, 2 work chargers: waiting 28 h -> 0. Crowded July
  (12 drivers, 1 work charger, 30% no home charger, 2 weeks): greedy 1 missed goal, 16.8 h waiting,
  18 kWh public; central 0 missed, 0 waiting, no public needed ($0.204 vs $0.206/kWh).
- When central beats greedy on price (sweep, Nov 16): only when work charging is the cheapest
  option AND work chargers are scarce. Then greedy cars queue and fall back to home/public prices,
  while central rotates cars through the charger. 1 charger, 10 drivers, $0.10 work fee: central
  8-12% lower $/kWh; 12 drivers, 30% no home charger: 19% lower at $0.10, 60% lower with free
  work charging (greedy 3/12 missed goals, central 0). With 2+ chargers or work pricier than home,
  they tie. Rule of thumb and full table: `team_notes/Centralized_Controller_Plan.md`.
  Unexplained: central 0.1-0.4% pricier in some January 2-3 charger runs (tie-break costs / 1% gap?).
- MARL agents (Nov 16-17; trained on Oct 2024 - Jun 2026, tested on 4 held-out weeks of Jul -
  Oct 2026). Bandit, 3 training seeds, 200 simulated days: default scenario (10 drivers, 3 work
  chargers) $0.201/kWh, no missed goals, vs greedy / central $0.199 and always-charge $0.240;
  crowded (12 sampled drivers, 1 work charger, 30% no home charger) $0.210, 170 h waiting,
  2/144 driver-weeks missed, vs greedy / central $0.204. So the bandit is within 1% of the
  baselines when chargers are plentiful and 3% behind when they are scarce (no coordination),
  and barely depends on the training seed. PPO (2,000 days) is behind and unstable: $0.210-0.235
  across 3 seeds in the default scenario; updating every 512 decisions helped more than training
  longer. Reward sizes: goal credit and buffer penalty hardly matter, the energy margin does
  (0 = missed goals, 5 cents = more queueing). Tables: `team_notes/MARL_Agent_Plan.md`.
- Value of time (Nov 17, `--value-of-time 19.4`): greedy switches its public charging from
  Level 2 to DC fast; the bandit stops making public trips (1/48 driver-weeks missed).
- Central system objective (Nov 17): January week, 10 drivers, 3 work chargers: work peak 21.6 kW
  -> 2.0 kW and all electricity bills $242 -> $192 (-21%), while drivers pay more per kWh.
  Details: `team_notes/Centralized_Controller_Plan.md`.
- Fixed fees (Nov 30): drivers' totals now include the home L2 charger's daily fee
  ($850/yr, ~$2.33/day) and a share of public stations' daily fees. $/kWh everywhere
  (`price_per_kwh`, `avg_price_per_kwh`, the comparisons, sweeps, `summarize`) is energy only,
  so the numbers above still compare; "Drivers paid" in run summaries now includes the fees.
- Greedy creates a midnight "shadow peak" (all homes start together). `--tie-break latest` exists.
- Work hub and both public stations lose money at these volumes (demand charges; DC fast's
  $350/month EV-L customer charge).

---

## Conventions

- **Windows repo, CRLF line endings.** Keep files CRLF. A checkout that shows every file as
  modified with equal insertions/deletions is line-ending noise only (`git diff --ignore-cr-at-eol`).
- Every tunable assumption goes in `config.py` with a comment naming its source; placeholders say
  PLACEHOLDER/TBD and get a TODO item.
- Docs: plain wording; spell out acronyms on first use (the team asked for full words).
- When something lands: tick `team_notes/TODO.md`, update `Modeling_Assumptions.md` if an
  assumption changed, set the box's `status=`/`todo=` in `scripts/make_uml_diagram.py` and re-run it
  (the diagram's progress panel is counted from TODO.md checkboxes).
- Tests: add to `tests/`; use `tests/helpers.py` (`simple_cfg`, `SIMPLE_DRIVER`) for round numbers;
  commute tests use `price_csv=None` flat prices (0.35 / 0.15) and no public stations by default.
- Price data ends Oct 2026; dates outside raise `KeyError`. Rate EV-L can't be a pass-through
  driver price (it depends on the monthly load factor).
- The commute animation fits at most 16 cars; long runs pick a frame step automatically.
- MARL: anything that changes `OBS_NAMES` or the action list makes old checkpoints unusable (Dec 2: `work_queue`
  was added, so checkpoints from before Dec 2 must be retrained). Split long training over several runs with
  `--max-seconds` / `--resume` and pass `--total-days` so PPO's schedule continues instead of restarting
  (`load_checkpoint` refuses them); retrain. Checkpoints live in the run folder (git-ignored).
  Reward sizes in `marl/reward.py` are placeholders. Compare strategies on $/kWh, waiting and
  missed goals: MARL agents end the week at ~80% charge, greedy and central near 45%.

## Git workflow

Branch per feature, pull request into `main`, majority vote on disagreements (`team_notes/TEAM.md`).
`main` has everything as of Nov 30: the centralized controller and MARL agents (PR #10),
Kathryn's fees / grid caps / price modes, and Lidia's `drivers-and-vehicles` (value of time per
driver). The UML exists twice: `decentralized_ev_charging_module_UML.drawio` is generated by
`scripts/make_uml_diagram.py`; `..._UML_nov_11.drawio` is the copy the team edits by hand in
draw.io (same cell ids, its own layout). Keep them in step when either changes.

## Sprints

| Sprint | Dates | Lead | Focus |
|---|---|---|---|
| 4 | Nov 9 - 22 | Nuo | centralized baseline (done Nov 11), RL environment + reward + first agents (done Nov 16), station pricing |
| 5 | Nov 23 - Dec 7 | Lidia & Kathryn | tune and train MARL agents, experiments, final presentation |

If time runs short, drop learning station agents and grid caps first.
