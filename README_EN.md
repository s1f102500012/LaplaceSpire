# LaplaceSpire

[简体中文](README.md) | **English**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Game Version](https://img.shields.io/badge/Slay%20the%20Spire%202-v0.114.0-orange.svg)](#status)
[![Target Mode](https://img.shields.io/badge/Mode-A10%20%E2%86%92%20Dread-purple.svg)](#status)
[![Core](https://img.shields.io/badge/Core-Rust%20%7C%20C%23-informational.svg)](#architecture)

> **An omniscient dual-core planning and solver system for Slay the Spire 2 (v0.114.0)** — validating the full pipeline on standard Ascension 10 first, then focusing on the harder **Dread** mode to probe the theoretical win-rate ceiling of each seed.

---

## Overview

Inspired by *Laplace's Demon*, **LaplaceSpire** exploits the fact that *Slay the Spire 2* is a fully deterministic seeded PRNG system under the hood: once a run starts on Floor 1, the draw order, room queues, relic grab bags, and RNG streams are completely determined.

Instead of training a single end-to-end policy over ~1,000 mixed combat and macro steps, LaplaceSpire splits the game cleanly into two specialized cores:

- **In-combat (~86% of decisions)**: Handled by an independent, high-fidelity Rust combat simulator and beam search solver (`laplace-kernel`) under perfect information.
- **Out-of-combat (~14% of decisions)**: Driven by a thin headless C# host wrapping the official `sts2.dll` for map, rewards, shops, events, rest sites, and post-combat hooks — guided by a dedicated macro neural network (`laplace-oracle`) and a whole-run omniscient beam planner (`laplace-planner`).
- **Unified Objective via Bellman Dynamic Pricing**: Before each fight, the macro value network computes exact marginal values for post-combat HP (`hpValueTableCenti`), per-slot potions, Max HP, and gold, injecting them directly into the Rust solver's objective function.

---

## Architecture

```mermaid
flowchart TD
    P["laplace-planner (Whole-Run Omniscient Beam Search · Step 3)
    Retains top run branches per floor · Global routing & deck-building"]
    O["laplace-oracle (Dedicated Macro Model · Step 2)
    Full-Deck Set Transformer · CombatOracleNet Surrogate · Bellman Pricing"]
    H["laplace-host (Thin C# Headless Host · Step 1)
    Runs official sts2.dll macro flow & real-game replay · Room snapshots & peek"]
    K["laplace-kernel (Rust Combat Kernel & Solver · Step 0)
    Standalone v0.114.0 6-character rules & beam search · Injectable pricing · Deterministic"]

    P -->|"Prior pruning / Value / Dynamic pricing"| O
    O -->|"Line-delimited JSON (14% macro steps)"| H
    H -->|"In-process P/Invoke (Resident C ABI)"| K
```

---

## Status

Development progresses across **Step 0 → Step 3**. **Step 0 and Step 1 are complete and merged on `main`**. Current work focuses on **Dread Mode · Ascension 10 · Defect**, closing the loop across macro-only PPO, the Rust combat solver, and macro search (full roadmap: [`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md)):

- [x] **Step 0: Rust Combat Kernel & Solver Ready** ([`plan/kernel-readiness-checklist`](docs/plan/kernel-readiness-checklist.md))
  - Kernel rule fixes Round 10 and Round 11 are merged on `main`: Round 10 fixes `NUNCHAKU`, `GENETIC_ALGORITHM` downgrade, and `KNIGHTS_ELITE`; Round 11 re-reads live upgrade state when a card is re-upgraded mid-resolution across 109 character and colorless cards.
- [x] **Step 1: Thin C# Macro Host ⇄ Rust Resident Handle Integration** ([`plan/step1-plan`](docs/plan/step1-plan.md) · [`host/protocol`](docs/host/protocol.md) · [`plan/integration-dec02`](docs/plan/integration-dec02.md))
  - Resident headless host ([`tools/laplace-host/`](tools/laplace-host/)) supporting `Standard / Dread` modes, in-process P/Invoke + real-game replay, map-boundary `snapshot / restore / peek`, and dynamic multi-process collection.
- [ ] **Step 2 / 3 (In Progress): Macro PPO Policy, Policy Retry & Policy-Guided Beam Search**
  - **Macro PPO Pilot (Merged on `main`, `python/laplace/rl/`)**: Policy head controls the 6 macro decision screens while the Rust solver handles all combats. On Dread A10 Defect (fixed 200 `DRV` seeds `tau = 0` eval; 2,000 fresh seeds/round `tau = 1` training): eval progressed from `r00` `10/200` (`r28`: `96/200`) to `r032` `115/200`, `r036` `117/200`, `r044` `121/200`, and `r046` **`127/200`**; training reached a current peak of `r044` **`989/2000`** (`r045`: `932/2000`; `r28`: `715/2000`). After merging kernel rounds 10–11 and reward-screen potion-swap decisions, re-evaluating `r046` reached **`139/200`** (paired vs. original `r046`: 14 wins / 2 losses, `p ≈ 0.004`; Floor-49 losses `30 → 22`; both changes were tested together and not separated). Annealing from `r046` to `r054` is in progress (`lr 3e-5`, `ent_coef 0.006`, `vf_coef 0.5`, `target_kl 0.01`, `lam 0.98`, eval every 2 rounds, preemptible checkpoint resume via `rl/spot.py`; first annealing round `r047`: train `978/2000`, `KL 0.0054`, entropy `0.458`; see [`plan/ppo-pilot`](docs/plan/ppo-pilot.md)).
  - **Policy Inputs v2 / v3 / v4 & Potion-Swap Decisions (Merged on `main`, `feat_ver = 4`)**: Extends v2 (event option content, 11-dim map downstream paths, upcoming-elite side branch; [`plan/policy-inputs-v2`](docs/plan/policy-inputs-v2.md)) with v3 (5 global omniscient side groups — ahead bosses, upcoming normal encounters, 13 relic-bag head/player-tail slots, event queue, next Ancient — plus candidate card enchantment/affliction embeddings and shop/card-select upgrade/enchantment/growth fixes) and v4 (6 zero-initialized branches fed by next-step host `peek`: true map room/event/shop/chest/encounter, combat rewards, event/rest outcomes, card-select outcomes, upcoming Ancient options, and deck structure stats). Reward-screen potion-swap decisions (when potion slots are full) moved to the policy network (warm-started from the heuristic with equal-value swaps treated as equivalent, `0.992` agreement; new params use `10×` lr for the first 5 rounds with teacher KL `0.1 → 0`).
  - **Training Speedups & Robustness Fixes (Merged on `main`)**: Added whole-round pre-padding, multiprocess encoding, optional data-parallel updates (`rl/ppo_fast.py`), and removed unused `node_scores` from policy encoding; added intra-round chunked spot resume (`rl/spot.py`), per-combat wall-clock budget cap and per-request timeout, plus fixes for thief-monster draft-state copy, hook callback concurrency, and dead-owner power handle resumption.
  - **Limited-Discrepancy Policy Retry (Merged on `main`, `rl/policy_retry.py`)**: Map-snapshot branching retry over alternative policy choices. Measured on 100 fresh Dread Defect seeds (`DRX-DEFECT-101..200`, ≤40 routes, ≤2 deviations): `r009` reaches **`59 / 100`** (Route 0: 6), `r012` reaches **`63 / 100`** (Route 0: 16, mean 323 combats/seed); latest-checkpoint benchmark pending (see [`plan/policy-retry`](docs/plan/policy-retry.md)).
  - **Macro Beam v0 & Policy-Guided Beam (`v0` merged; `python/beam-policy-v2` in progress, unmerged)**: Hand-crafted `v0` measured `9 / 18` (width 4) and `8 / 14` (width 6) on Standard A10 small samples (no same-seed greedy control; untested on Dread; [`plan/macro-beam-v0-results`](docs/plan/macro-beam-v0-results.md)). Branch `python/beam-policy-v2` wires full-screen PPO actor control, probability gating, greedy-line reservation, value-blended ranking, and per-act budgets; unit tests and a 1-seed smoke test passed (unmerged; [`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md)).

### Benchmark Highlights (Offline Host · `v0.114.0`, not verified in live GUI client)

| Verification | Result | Scope & Notes |
|---|---|---|
| **Unit & Integration Tests** | Rust **467/467** + Python regression passing | Regression on `main` |
| **Real-Game Lockstep Fuzzing** | **458 fights / 11,588 steps, 0 divergences** | Randomly generated runs (`Standard` & `Dread`) |
| **Route Replay in `sts2.dll`** | **61 / 61** exact outcome match, **0 overestimates** | All 7 terminal summary fields match 61/61 |
| **vs. Original C# Solver** | **72 vs 68** wins, **35.3 vs 36.7** adj. HP loss | 114 valid A10 Elite/Boss fights, 4 threads |
| **Dread Macro PPO (Single-Pass)** | Eval **`r046 127/200`** (re-eval **`139/200`**); Train peak **`r044 989/2000`** | Offline measured (Defect `Dread` A10, fixed 200 `DRV` seeds `tau=0`: `r00 10` / `r28 96` / `r32 115` / `r36 117` / `r44 121` / `r46 127`; train `tau=1` 2,000 fresh seeds/round: `r45 932`, annealing round 1 `r047 978`; `139/200` re-evaluates `r046` with kernel rounds 10–11 + potion-swap merged, paired vs. orig `r046` 14W/2L `p≈0.004`, both changes unseparated) |
| **Dread Policy Retry** | `r009` **`59 / 100`**; `r012` **`63 / 100`** | Measured (`DRX-DEFECT-101..200`, ≤40 routes, ≤2 devs; Route 0: 6 and 16; latest checkpoint pending) |
| **Dread Act 3 Boss Probe** | 2× / 4× budget flipped 1 fight each; final wins **0 / 35** | Measured (`r012`, 35 Act 3 boss losses re-solved; bottleneck confirmed as deck/HP margin) |
| **Macro Beam v0 (Standard A10)** | Width 4 **`9 / 18`**; Width 6 **`8 / 14`** | Measured (hand-crafted eval, no same-seed control; untested on Dread) |
| **Policy-Guided Beam (Unmerged)** | 1-seed smoke passed (B=1 exact 77-step match; B=4 floor 49, 110 solves) | Measured (`python/beam-policy-v2`, 1-seed pipeline smoke only; batch comparison pending) |

---

## Quick Start (Standalone Combat CLI)

The standalone Rust combat kernel and solver require **no game files and no .NET runtime** — only a Rust toolchain:

```bash
# 1. Build the release CLI
cargo build --release -p sts2-cli

# 2. Check supported version and entity counts
target/release/sts2 info

# 3. Solve a sample combat scenario
target/release/sts2 solve scenarios/silent-two-enemies.json --nodes 20000

# 4. Benchmark on the community real-deck corpus
target/release/sts2 bench corpus/community/scenarios \
    --policy tools/policy-lab/policies/prod.json \
    --boss-policy tools/policy-lab/policies/prod-boss.json \
    --refine-turns 3 --jobs 2 -o target/bench-community.json
```

> [!NOTE]
> - Detailed documentation in `docs/` is primarily written in Chinese. See [`docs/reference/cli.md`](docs/reference/cli.md) for all `sts2` subcommands, policy/pricing JSON formats, and scenario schemas, and [`docs/README.md`](docs/README.md) for the full documentation index.
> - Running the C# lockstep host or headless runner against `sts2.dll` requires your own local copy of *Slay the Spire 2* v0.114.0 and the .NET SDK (no game files are included in this repository). See [`tools/lockstep-host/README.md`](tools/lockstep-host/README.md).

---

## Repository Layout

| Path | Description |
|---|---|
| `sts2-types` | Entity ID enums, bitflags, deterministic RNG, and decimal math |
| `sts2-kernel` | Combat state, rule engine, snapshot I/O (`LiveStateJson`), and terminal summaries |
| `sts2-content` | Full v0.114.0 cards, powers, relics, potions, monsters, and generation pools |
| `sts2-search` | Beam search, parallel turn refinement, TT, POR, and injectable resource pricing |
| `sts2-ffi` | C ABI shared library (`sts2_combat_rs`) with host wire and resident handle entrypoints |
| `sts2-cli` | Standalone `sts2` CLI for scenario creation, solving, benchmarking, replay, and diagnostics |
| `python/` | `laplace` Python package: host client, macro heuristics, whole-run beam search, cloud sharded collection, training & evaluation |
| `scenarios/` | Sample and synthetic benchmark combat scenarios |
| `corpus/` | Community (`community/`), restored (`restored/`), and gatekeeper corpora with reference tables |
| `tools/` | Resident C# macro host (`laplace-host/`), lockstep host (`lockstep-host/`), cloud batch scripts (`cloud/`), source fingerprinting, and experiment scripts |
| `docs/` | Architecture plans, interface specs, fidelity audits, profiling reports, and known issues ([`docs/README.md`](docs/README.md)) |

---

## Key Documentation

| Topic | Entry Points |
|---|---|
| **Overall Roadmap (Current)** | [`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md) (three-tier funnel, 3-arm benchmark & next steps) |
| **Macro PPO Pilot & Inputs v2** | [`plan/ppo-pilot`](docs/plan/ppo-pilot.md) · [`plan/policy-inputs-v2`](docs/plan/policy-inputs-v2.md) · [`plan/policy-head-v1`](docs/plan/policy-head-v1.md) |
| **Policy Retry & Macro Beam** | [`plan/policy-retry`](docs/plan/policy-retry.md) · [`plan/macro-beam-v0-results`](docs/plan/macro-beam-v0-results.md) · [`host/protocol`](docs/host/protocol.md) |
| **CLI & Scenario Spec** | [`docs/reference/cli.md`](docs/reference/cli.md) |
| **FFI & Resource Pricing** | [`reference/ffi-resident-handle`](docs/reference/ffi-resident-handle.md) · [`reference/resource-pricing`](docs/reference/resource-pricing.md) |
| **Fidelity & Known Issues** | [`fidelity/replay-in-game`](docs/fidelity/replay-in-game.md) · [`known-issues`](docs/known-issues.md) |
| **Full Documentation Index** | [`docs/README.md`](docs/README.md) |

---

## License & Acknowledgments

Released under the **MIT License**. See [`LICENSE`](LICENSE), [`NOTICE.md`](NOTICE.md), and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for full copyright and attribution records.

- The Rust combat kernel and search engine were originally forked from **[CombatSolver](https://github.com/Torch1230/CombatSolver)** (MIT, commit `b3398d8e`), which incorporates combat simulation logic derived from **[Random Foreseer](https://github.com/hotwords123/StS2.RandomForeseer)** (MIT).
- Offline headless hosting techniques and prototype snippets adapt portions of **[AlphaDefect](https://github.com/hmty-CHEN/AlphaDefect-Public)** (MIT).
- *Slay the Spire 2* is a game by Mega Crit. This repository contains no game assets or assemblies and is not affiliated with or endorsed by Mega Crit.
