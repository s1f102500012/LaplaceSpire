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

Development follows a **search-first → value/policy learning → RL closed-loop** roadmap (see [`plan/route-search-first`](docs/plan/route-search-first.md) · [`plan/route-followup-6`](docs/plan/route-followup-6.md)). **Step 0 and Step 1 are complete and merged on `main`**; work is currently focused on **Step 2 / Step 3**, first pushing single-character **Defect A10** (`Standard`) win rate and closing the neural-search/RL loop before scaling to all six characters and **Dread** mode:

- [x] **Step 0: Rust Combat Kernel & Solver Ready** (see [`plan/kernel-readiness-checklist`](docs/plan/kernel-readiness-checklist.md))
- [x] **Step 1: Thin C# Macro Host ⇄ Rust Resident Handle Integration** (see [`plan/step1-plan`](docs/plan/step1-plan.md) · [`host/protocol`](docs/host/protocol.md) · [`plan/integration-dec02`](docs/plan/integration-dec02.md))
  - Resident headless host ([`tools/laplace-host/`](tools/laplace-host/)) supporting `Standard / Dread` modes, in-process P/Invoke + real-game replay, room-boundary `snapshot / restore / peek`, automatic Floor-48 non-final Act-3 boss detection, and resident memory bounds.
  - Full event sweep, offline fidelity audit, Dread-mode audit, and 64-core Linux cloud sharded collection pipeline operational.
- [ ] **Step 2 / 3 (In Progress): Whole-Run Beam Search, Macro Value Model & RL Closed-Loop**
  - **Heuristic Baselines (M0)**: Implemented four macro policies plus perturbed variants (`<policy>@<eps>`); across 2,471 fresh A10 seeds, `GreedyElite` reaches **22.1%** overall win rate vs. **13.8%** for `Balanced`.
  - **Whole-Run Beam Search (`macro-beam v0`)**: Implemented per-floor beam search, niche quotas, counterfactual rollouts, and 9 macro/card-fork ablation switches ([`plan/macro-beam-v0-results`](docs/plan/macro-beam-v0-results.md)); fresh-seed Defect A10 `v0` baseline is **37.5%** (97/259), with the Floor-48 double-boss pricing fix adding **+3.7 pp** on 108 paired seeds.
  - **Macro Value Model (`laplace-oracle`)**: Branch `python/laplace-oracle-v1` has iterated to **v1.2** (source conditioning, residual linear skip, observed combat telemetry, auxiliary HP-loss heads, and fold-standardized OOF evaluation), lifting all-character beam `f12-33` OOF AUROC from **0.579** (`V_0`) to **0.756** ([`plan/laplace-oracle-v1-spec`](docs/plan/laplace-oracle-v1-spec.md)).
  - **Active Next Steps**: Running a 9-arm paired Defect A10 beam ablation + 18,000 perturbed-greedy runs + best-arm beam batch on a 64-core cloud worker, followed by plugging gated neural value / empirical priors into beam search (Expert Iteration) and adding an action policy head for same-seed RL (GRPO).

### Benchmark Highlights (Offline Host · `v0.114.0`)

| Verification | Result | Notes |
|---|---|---|
| **Unit & Integration Tests** | Rust **467/467** + Python **157+** passing | Clean regression on `main` |
| **Real-Game Lockstep Fuzzing** | **458 fights / 11,588 steps, 0 divergences** | Randomly generated runs (`Standard` & `Dread`) |
| **Route Replay in `sts2.dll`** | **61 / 61** exact outcome match, **0 overestimates** | All 7 terminal summary fields match 61/61 |
| **vs. Original C# Solver** | **72 vs 68** wins, **35.3 vs 36.7** adj. HP loss | 114 valid A10 Elite/Boss fights, 4 threads |
| **Greedy Fresh-Seed Baseline (A10)** | `GreedyElite` **22.1%** vs. `Balanced` **13.8%** | 2,471 fresh seeds across 6 chars (Defect 13.7% vs. 7.7%) |
| **Macro Beam Baseline (A10)** | Defect `v0` **37.5% (97/259)** | Fresh cloud seeds; Floor-48 pricing fix **+3.7 pp** (108 paired) |
| **Macro Value Model v1.2** | Beam `f12-33` AUROC **0.756** (`V_0` 0.579) | 5-fold seed-grouped OOF (`python/laplace-oracle-v1`, with telemetry) |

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

## License & Acknowledgments

Released under the **MIT License**. See [`LICENSE`](LICENSE), [`NOTICE.md`](NOTICE.md), and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for full copyright and attribution records.

- The Rust combat kernel and search engine were originally forked from **[CombatSolver](https://github.com/Torch1230/CombatSolver)** (MIT, commit `b3398d8e`), which incorporates combat simulation logic derived from **[Random Foreseer](https://github.com/hotwords123/StS2.RandomForeseer)** (MIT).
- Offline headless hosting techniques and prototype snippets adapt portions of **[AlphaDefect](https://github.com/hmty-CHEN/AlphaDefect-Public)** (MIT).
- *Slay the Spire 2* is a game by Mega Crit. This repository contains no game assets or assemblies and is not affiliated with or endorsed by Mega Crit.
