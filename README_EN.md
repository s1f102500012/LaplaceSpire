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

Development proceeds from **Step 0 → Step 3** and is currently in **Step 1**. The pipeline is first brought up and verified on **Ascension 10** (`Standard`), then shifted to **Dread** mode as the primary target (keeping A10 as a reference baseline).

- [x] **Step 0: Rust Combat Kernel & Solver Ready** (see [`KERNEL-READINESS-CHECKLIST`](docs/KERNEL-READINESS-CHECKLIST-2026-12-01.md))
- [ ] **Step 1: Thin C# Macro Host ⇄ Rust Resident Handle Integration (In Progress)**
  - Completed offline host spike and 6-character, 60-run (1,090 fights) A10 full-run smoke test ([`LAPLACE-STEP1-PLAN`](docs/LAPLACE-STEP1-PLAN-2026-12-01.md) · [`LAPLACE-RUN-SMOKE`](docs/LAPLACE-RUN-SMOKE-2026-12-01.md)).
  - Currently finalizing the resident host (with `Standard / Dread` mode support), in-process P/Invoke + replay loop, test-mode fidelity fixes, and a read-only live-game verification check.
- [ ] **Step 2: `CombatOracleNet` Surrogate, `laplace-oracle` Macro Model & Bellman Pricing** (design complete, pending Step 1 validation; see [`LAPLACE-STEP2-DESIGN`](docs/LAPLACE-STEP2-DESIGN-2026-12-01.md))
- [ ] **Step 3: `laplace-planner` Whole-Run Omniscient Search on A10 & Dread Mode**

### Step 0 Benchmark Highlights

| Verification | Result | Notes |
|---|---|---|
| **Unit & Integration Tests** | **467 / 467** passing | Clean regression on `main` |
| **Real-Game Lockstep Fuzzing** | **458 fights / 11,588 steps, 0 divergences** | Randomly generated runs (includes `Standard` & `Dread` fights) |
| **Route Replay in `sts2.dll`** | **61 / 61** exact outcome match, **0 overestimates** | All 7 terminal summary fields match 61/61 |
| **vs. Original C# Solver** | **72 vs 68** wins, **35.3 vs 36.7** adj. HP loss | 120 A10 Elite/Boss fights (114 valid), 4 threads; Rust includes turn refinement (~3× median runtime) |
| **Multi-Thread Determinism** | Bit-identical across any `--dop` | Exact same nodes & actions for `--dop 1/2/4/N` without wall-clock limits |
| **Resident C ABI & Fast Preset** | Stable **~90 MB** RSS across 400 solves | Normal-fight fast preset (beam 24 / 5k nodes): **0.71%** win/loss flip, **+1.07** avg HP loss vs. prod |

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
> - Detailed documentation in `docs/` is primarily written in Chinese. See [`docs/CLI-REFERENCE.md`](docs/CLI-REFERENCE.md) for all `sts2` subcommands, policy/pricing JSON formats, and scenario schemas, and [`docs/README.md`](docs/README.md) for the full documentation index.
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
| `scenarios/` | Sample and synthetic benchmark combat scenarios |
| `corpus/` | Community (`community/`), restored (`restored/`), and gatekeeper corpora with reference tables |
| `tools/` | Lockstep host (`lockstep-host/`), host spike (`laplace-host-spike/`), source fingerprinting, transpiler audit, and experiment scripts |
| `docs/` | Architecture plans, interface specs, fidelity audits, profiling reports, and known issues ([`docs/README.md`](docs/README.md)) |

---

## License & Acknowledgments

Released under the **MIT License**. See [`LICENSE`](LICENSE), [`NOTICE.md`](NOTICE.md), and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for full copyright and attribution records.

- The Rust combat kernel and search engine were originally forked from **[CombatSolver](https://github.com/Torch1230/CombatSolver)** (MIT, commit `b3398d8e`), which incorporates combat simulation logic derived from **[Random Foreseer](https://github.com/hotwords123/StS2.RandomForeseer)** (MIT).
- Offline headless hosting techniques and prototype snippets adapt portions of **[AlphaDefect](https://github.com/hmty-CHEN/AlphaDefect-Public)** (MIT).
- *Slay the Spire 2* is a game by Mega Crit. This repository contains no game assets or assemblies and is not affiliated with or endorsed by Mega Crit.
