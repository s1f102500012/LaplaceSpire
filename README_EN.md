# LaplaceSpire

[简体中文](README.md) | **English**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Game Version](https://img.shields.io/badge/Slay%20the%20Spire%202-v0.114.0-orange.svg)](#status)
[![Target Mode](https://img.shields.io/badge/Mode-Dread%20A10-purple.svg)](#status)
[![Core](https://img.shields.io/badge/Core-Rust%20%7C%20C%23%20%7C%20Python-informational.svg)](#architecture)

> **An omniscient dual-core solver and planning system for Slay the Spire 2 (`v0.114.0`)**: a standalone Rust engine solves combats exactly under perfect information, while a thin headless C# host wrapping official `sts2.dll` pairs with an omniscient macro PPO policy and limited-discrepancy search targeting **Dread** Ascension 10.

---

## Overview

Physicist Pierre-Simon Laplace imagined *Laplace's Demon*: an intellect that, knowing the exact state of a system at one moment, could compute its entire future. *Slay the Spire 2* looks stochastic on the surface, yet under the hood it is a completely deterministic seeded PRNG system — from Floor 1 onward, a single seed fixes every draw order, room queue, relic grab bag, and RNG stream.

**LaplaceSpire** pushes this property to the limit. Rather than training one end-to-end network over ~1,000 mixed steps, it splits combat and macro decisions into two specialized cores:

- **In-combat (Standalone Rust Combat Kernel & Beam Solver)**: `laplace-kernel` implements full `v0.114.0` 6-character combat rules and searches optimal play lines under perfect information, with injectable resource pricing (`ResourcePricing`).
- **Out-of-combat (Thin C# Headless Host + Omniscient Macro Policy & Search)**: `laplace-host` drives official `sts2.dll` for map, card rewards, shops, events, rest sites, potion swaps, and post-combat transitions, exposing map-boundary `snapshot / restore / peek`. A dedicated macro PPO policy (`feat_ver = 4`) handles single-pass play, backed by limited-discrepancy retry (`policy_retry`) and policy-guided beam search on hard seeds.

---

## Architecture

```mermaid
flowchart TD
    P["Macro Search (Step 3 · python/laplace/rl & search)
    Limited-Discrepancy Retry (Early-Stop) · Policy-Guided Beam Search"]
    O["Macro Policy Network (Step 2 · feat_ver = 4)
    Set Transformer · Omniscient Queues & Next-Step Peek · PPO"]
    H["laplace-host (Step 1 · Thin C# Headless Host)
    Runs official sts2.dll macro flow & real-game replay · Snapshots & Peek"]
    K["laplace-kernel (Step 0 · Rust Combat Kernel & Solver)
    Standalone v0.114.0 6-character rules & beam search · Injectable pricing"]

    P -->|"Candidate ranking / Snapshot branching"| O
    O -->|"Macro actions (line-delimited JSON)"| H
    H -->|"In-process P/Invoke (Resident C ABI)"| K
```

---

## Status

- [x] **Step 0: Rust Combat Kernel & Solver** ([`plan/kernel-readiness-checklist`](docs/plan/kernel-readiness-checklist.md))
  - Standalone `v0.114.0` engine, beam solver, resident C ABI, and rule fidelity fixes through Round 11 (`NUNCHAKU`, `GENETIC_ALGORITHM` downgrade, `KNIGHTS_ELITE`, and live re-upgrade state reads across 109 character and colorless cards).
- [x] **Step 1: Thin C# Headless Host ⇄ Rust Resident Handle** ([`host/protocol`](docs/host/protocol.md))
  - [`tools/laplace-host/`](tools/laplace-host/) supports `Standard / Dread` modes, in-process solving and real-game replay, map-boundary snapshots, and next-step room/outcome `peek`.
- [x] **Step 2: Dread Macro PPO & Omniscient Inputs (Defect)** ([`plan/ppo-pilot`](docs/plan/ppo-pilot.md))
  - Policy network covers the 6 macro decision screens plus full-slot potion-swap decisions (warm-started from the heuristic at `0.992` equivalence agreement), with inputs at `feat_ver = 4` (global omniscient queues + exact next-step `peek` + deck stats), multiprocess update speedups (`rl/ppo_fast.py`), and chunked spot-instance resume (`rl/spot.py`). Annealing (`r046 → r054`) is currently running.
- [ ] **Step 3 (In Progress): Whole-Run Solving, Live-Client Verification & Multi-Character Scaling** ([`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md))
  - Limited-discrepancy retry ([`rl/policy_retry.py`](python/laplace/rl/policy_retry.py)) and policy-guided beam search (`search/policy_actor.py`, `--policy-actor`) are merged on `main`; the live GUI replay mod (`tools/replay-mod`) is under branch validation. Next steps: stratified multi-seed live GUI verification, Floor-48 double-boss pricing rules, and scaling beyond Defect.

---

## Results at a Glance (Offline Host · `v0.114.0`, not batch-verified in live GUI)

| Metric | Measured Result | Scope & Notes |
|---|---|---|
| **Unit & Integration Tests** | Rust **467/467** + Python regression passing | Regression on `main` |
| **Combat Kernel Fidelity** | Lockstep **458 fights / 11,588 steps, 0 divergences**; Replay **61 / 61** | Random runs (`Standard` & `Dread`); 0 overestimates in `sts2.dll` replay |
| **vs. Original C# Solver** | **72 vs 68** wins, **35.3 vs 36.7** adj. HP loss | 114 valid A10 Elite/Boss fights, 4 threads |
| **Dread Single-Pass Policy** | **`127 / 200` (63.5%)** → re-eval **`139 / 200` (69.5%)** | Defect `Dread` A10, fixed 200 `DRV` seeds `tau = 0` (`r00` start: `10 / 200`; `139 / 200` re-evaluates `r046` with kernel rounds 10–11 + potion-swap merged, paired vs. original `r046`: 14W/2L `p ≈ 0.004`, changes unseparated) |
| **Dread Policy Retry** | **`95 / 100` (95.0%)** | Defect `Dread` A10, `r033` checkpoint, 100 fresh `DRX` seeds, ≤40 routes, ≤2 devs (Route 0: `53 / 100`, 528 total routes, mean 5.3 routes/seed) |
| **Live GUI Client Replay** | **1 / 1** victory (1,017/1,017 checks matched) | Branch `tools/replay-mod` (unmerged), 1-run proof; multi-seed live verification pending |

> Full round-by-round training curves (`r00 → r46` and annealing), zero-out ablations, earlier baselines (`r009 / r012` retry, Standard A10 `macro-beam v0`), and methodology caveats are documented in [`docs/plan/ppo-pilot.md`](docs/plan/ppo-pilot.md) and [`docs/plan/policy-retry.md`](docs/plan/policy-retry.md).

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
> - Detailed documentation in `docs/` is primarily written in Chinese. See [`docs/reference/cli.md`](docs/reference/cli.md) for all `sts2` subcommands, pricing JSON formats, and scenario schemas.
> - Running the C# lockstep host or headless runner against `sts2.dll` requires your own local copy of *Slay the Spire 2* `v0.114.0` and the .NET SDK (no game files are included in this repository). See [`tools/lockstep-host/README.md`](tools/lockstep-host/README.md).

---

## Repository Layout

| Path | Description |
|---|---|
| `sts2-types` | Entity ID enums, bitflags, deterministic RNG, and decimal math |
| `sts2-kernel` | Combat state, rule engine, snapshot I/O (`LiveStateJson`), and terminal summaries |
| `sts2-content` | Full `v0.114.0` 6-character & colorless cards, powers, relics, potions, monsters, and pools |
| `sts2-search` | Combat beam search, parallel turn refinement, TT, POR, and injectable resource pricing |
| `sts2-ffi` | C ABI shared library (`sts2_combat_rs`) with resident handle entrypoints |
| `sts2-cli` | Standalone `sts2` CLI for scenario creation, solving, benchmarking, replay, and diagnostics |
| `python/` | `laplace` package: host client, omniscient features & policy models, PPO training, retry, and beam search |
| `tools/` | Thin C# headless host (`laplace-host/`), lockstep host (`lockstep-host/`), and batch scripts |
| `scenarios/` · `corpus/` | Sample scenarios, community real-deck corpus, and gatekeeper benchmarks |
| `docs/` | Roadmap, experiment logs, interface specs, fidelity audits, and known issues ([`docs/README.md`](docs/README.md)) |

---

## Key Documentation

| Topic | Documents |
|---|---|
| **Current Roadmap** | [`plan/omniscient-planner-roadmap`](docs/plan/omniscient-planner-roadmap.md) |
| **Macro PPO & Policy Inputs** | [`plan/ppo-pilot`](docs/plan/ppo-pilot.md) · [`plan/policy-inputs-v2`](docs/plan/policy-inputs-v2.md) · [`plan/policy-head-v1`](docs/plan/policy-head-v1.md) |
| **Macro Search & Host Protocol** | [`plan/policy-retry`](docs/plan/policy-retry.md) · [`host/protocol`](docs/host/protocol.md) |
| **CLI & Interface Reference** | [`reference/cli`](docs/reference/cli.md) · [`reference/ffi-resident-handle`](docs/reference/ffi-resident-handle.md) · [`reference/resource-pricing`](docs/reference/resource-pricing.md) |
| **Fidelity & Known Issues** | [`fidelity/replay-in-game`](docs/fidelity/replay-in-game.md) · [`known-issues`](docs/known-issues.md) · [`docs/README.md`](docs/README.md) |

---

## License & Acknowledgments

Released under the **MIT License**. See [`LICENSE`](LICENSE), [`NOTICE.md`](NOTICE.md), and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for full copyright and attribution records.

- The Rust combat kernel and search engine were originally forked from **[CombatSolver](https://github.com/Torch1230/CombatSolver)** (MIT, commit `b3398d8e`), which incorporates combat simulation logic derived from **[Random Foreseer](https://github.com/hotwords123/StS2.RandomForeseer)** (MIT).
- Offline headless hosting techniques and prototype snippets adapt portions of **[AlphaDefect](https://github.com/hmty-CHEN/AlphaDefect-Public)** (MIT).
- *Slay the Spire 2* is a game by Mega Crit. This repository contains no game assets or assemblies and is not affiliated with or endorsed by Mega Crit.
