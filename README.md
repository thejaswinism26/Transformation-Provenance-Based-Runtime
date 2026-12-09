# TPRR: Transformation-Provenance-Based Runtime Rollback

Find the compiler transformation that slowed a code region and undo only that one.

## Run it (Ubuntu / WSL on Windows: step-by-step in WINDOWS.md)
    bash setup.sh                     # once: LLVM 18 (+ dev headers), clang 18, cmake, python3; builds plugin
    bash run_review2.sh quick         # ~1-2 min: v2 pipeline on the micro benchmarks + gemm
    bash run_review2.sh full          # ~10 min: + 6 PolyBench kernels, 10 measured runs each
    bash run_review2.sh full unroll8  # Review 1 settings (unroll x8, vector width 4 forced) -> out2-unroll8/
    bash run_all.sh                   # v1 (Review 1) Python prototype, unchanged

`run_review2.sh` builds the plugin itself the first time (`cmake -S plugin -B build && cmake --build build`).

### On macOS (Intel or Apple Silicon): functional, but do not use it for timing
Known issue: under Docker on Apple Silicon, the timing harness measures vectorized loops ~7x slower than
the same binaries run directly (gemm 34.8 ms vs 4.9 ms), so attribution wrongly flags vectorization.
Cause not yet found (not core pinning, env padding or -mcpu=native). Use Linux/WSL on x86 for numbers.

The runtime monitor uses Linux-only interfaces (perf_event_open, POSIX timers, ELF/DWARF tools), so run TPRR in
the included Ubuntu 24.04 container (`.devcontainer/`): install Docker Desktop and the VS Code "Dev Containers"
extension, open this folder in VS Code, click **Reopen in Container** (first time ~5-10 min; the plugin is built
automatically), then run `./run_review2.sh quick` in the VS Code terminal. Skip `setup.sh` there.
On Apple Silicon the container is ARM Linux: numbers differ from x86 (NEON instead of AVX), and counters fall back
to software events because Docker Desktop exposes no hardware PMU. Timing, sampling and everything else work.

## v2 pipeline (Review 2)
| Stage | File | What it does |
|---|---|---|
| 1 Provenance compiler | `plugin/TPRRPlugin.cpp` | Out-of-tree LLVM 18 pass plugin (`opt -load-pass-plugin`). PassInstrumentation callbacks fingerprint every region before/after each tracked pass and stamp the regions that changed with `!tprr.prov` (id, pass, order, params). Loop regions are keyed by source location (`gemm.c:93:8:loop`), so they are stable across rebuilds and cloned code inherits its parents' stamps. Stamps are re-applied at the end of the pipeline because passes drop unknown metadata. Also applies per-region rollback rules and inserts runtime probes. |
| 2 Provenance map | `tprr_build.py` | Region -> ordered transformations with parameters (vector width, interleave, unroll factor from optimization remarks) and address ranges (symbols + DWARF line table). Written to `tprr_map.json` and embedded in a `.tprr` section of the binary. |
| 3 Runtime monitor | `runtime/tprr_rt.c`, `tprr_monitor.py` | Entry/exit probes read the TSC around each monitored loop nest. Per-region counters via `perf_event_open` (cycles, instructions, branch misses, L1-I misses; software fallback when the machine has no PMU, e.g. VMs/WSL). Timer-driven PC sampling mapped to regions through the map's address ranges. Noise protocol: pinned core, 3 warm-ups discarded, 10 runs, median, environment size varied per run, variants interleaved in shuffled order. |
| 4 Attribution engine | `tprr_attribution.py` | Leave-one-out, then pairs among each region's top-3 suspects: 1 + n + C(3,2) = 9 builds per region instead of 2^5 = 32. `harm(Ti) = t(all) - t(all\Ti)`; `I(Ti,Tj) = t(all) - t(\Ti) - t(\Tj) + t(\Ti,Tj)`. A pass is harmful only if removing it speeds the region up by >2% and the 95% bootstrap CI excludes 0. Identical code without a pass = pooled (cannot affect that region). |
| 5 Selective rollback | `tprr_selective.py` | Rebuild with only the harmful pass off, only for the flagged region (table below); verifies via provenance that the pass no longer acts on that loop nest and every other pass is replayed; compares no rollback / whole-version rollback / offline autotuning / selective. |
| 6 Hot-swap (prototype) | `runtime/tprr_swap.[ch]`, `tprr_hotswap.py`, `bench/micro/swap.c` | Rebuilds only the flagged function as a `.so` and swaps it into the running program (`dlopen` + trampoline pointer, at a safe point after `SIGUSR1`). Not yet: undo-if-slower loop and decision log. |

## Six extensions (on top of the v2 pipeline)
| # | Feature | Where | What it does |
|---|---|---|---|
| 1 | Causal interaction diagnosis | `tprr_attribution.py` (`diagnose`) | For each regression, says whether one pass hurts **on its own**, **only together with** another pass (timing: harm(Ti \| Tj on) vs harm(Ti \| Tj off) from the pair runs), or only as a **combination** (neither alone, both together). Provenance adds the mechanism: Tj **enables** Ti when, without Tj, Ti no longer acts on the loop. A pass that only looks harmful because it enables the real culprit is reported as an enabler and kept. |
| 2 | Minimal-change recovery | `tprr_selective.py` (`minimal_change`) | Of all per-loop rollbacks found, applies the fewest that recover the achievable gain: a change is added only while the missing gain is > 2% of the time in monitored loops. Reports how many (pass, loop) changes vs whole-version rollback (5 passes everywhere) and autotuning (k passes everywhere). |
| 3 | Confidence-aware optimization | `tprr_kb.py` (`predict`, `confident`), `tprr_attribution.py` | Before testing a variant, predict its effect with an uncertainty interval. Decide **without testing** only if the interval clears the 2% threshold (lower bound > 2%: roll back; upper bound < 2%: keep); otherwise build and measure it. Applied rollbacks are always verified by measurement in the selective stage. |
| 4 | Cross-architecture transfer | `tprr_kb.py` | Results measured on other CPUs are a prior for this CPU, with the uncertainty widened by how different they are: same ISA and vector width +-max(5, 25%), same ISA other width +-max(10, 50%), other ISA (x86 vs ARM) +-max(25, 100%). Robust effects transfer and save tests; fragile ones are tested. |
| 5 | Regression memory | `knowledge/tprr_kb.json` | Every measured effect, every rollback's real gain and every failed configuration (wrong output, rollback that did not help), keyed by CPU, compiler profile, benchmark source hash and loop. Known results are not re-measured (unless the loop's time changed by > 30%: the data changed); known failures are not tried again. `python3 tprr_kb.py show` |
| 6 | Correctness-constrained optimization | `tprr_correctness.py` | Every configuration's output is compared with the reference build (all tracked passes off) on every test input; a configuration that is faster but changes the output is rejected before it is measured, chosen or remembered as good. PolyBench: its own array dump; micro benchmarks: exact bytes of each loop's output on 2 inputs. `--selftest` injects a faster-but-wrong "optimization" (plugin: `TPRR_INJECT_FAULT`) and shows it is rejected. |

What is new vs what already existed: pairwise interaction numbers and per-loop smallest rollback were in the
v2 attribution; features 1 and 2 turn them into an explicit cause and a program-level minimal change set.
Features 3-6 are new.

How one transformation is switched off for one region:

| Transformation | Mechanism |
|---|---|
| T1 inline | `noinline` on the call sites that bring the region in |
| T2 licm | plugin skips LICM on loops of that nest (`ShouldRunOptionalPass` callback) |
| T3 loop-vectorize | `llvm.loop.vectorize.enable = false` on that nest |
| T4 loop-unroll | `llvm.loop.unroll.disable` on that nest |
| T5 slp-vectorize | plugin skips SLP on the function holding the region |

### Benchmarks (`python3 tprr_build.py --list`)
- PolyBench/C 4.2.1 (MEDIUM): gemm, 2mm, syr2k, atax, jacobi-2d, seidel-2d (`bench/polybench`, unmodified)
- `mix`: three regions in one program; vectorization helps two and hurts one (rarely taken branch)
- `regions`: the Review 1 regions (`regions/*.c` + `driver.c`) as one program
- `swap`: hot-swap demo

`TPRR_MODE=1` switches the guarded regions to inputs where the branch is always taken (vectorization then helps).

### Using the tools directly
    python3 tprr_build.py gemm                                    # build + print provenance map
    python3 tprr_build.py gemm --disable T4                       # one attribution variant
    python3 tprr_build.py gemm --rollback "T4@gemm.c:93:8:loop"   # selective rollback rule
    python3 tprr_monitor.py gemm                                  # monitor: timing, counters, sampling
    python3 tprr_attribution.py mix                               # attribution -> out2/mix/attribution.json
    python3 tprr_selective.py mix                                 # rollback + 4-strategy comparison
    python3 tprr_selective.py --summary                           # results table -> out2/summary.md
    python3 tprr_hotswap.py                                       # hot-swap demo
    python3 tprr_correctness.py --selftest                        # correctness gate rejects a faster-but-wrong build
    python3 tprr_correctness.py gemm                              # check every built variant of gemm
    python3 tprr_kb.py show                                       # what the knowledge base remembers, per CPU
    python3 tprr_attribution.py mix --no-kb                       # ignore the knowledge base: test everything

Plugin environment variables: `TPRR_MAP_OUT`, `TPRR_DISABLE=T3,T4`, `TPRR_ROLLBACK="T4@<region>;T5@func:<name>"`,
`TPRR_PROBES=1`, `TPRR_PROBE_FILTER=kernel_`, `TPRR_PARANOID=1` (validates the fingerprint cache; slower),
`TPRR_INJECT_FAULT=<region>` (correctness self-test only).
Knowledge base: `TPRR_KB=0` (off), `TPRR_KB_FILE=<path>`, `TPRR_TARGET_OVERRIDE="<name>"` (test hook: pretend to be another CPU).
Build knobs: `TPRR_CFLAGS` (default `-O3 -march=native`), `TPRR_OPT_FLAGS`, `TPRR_DATASET`, `TPRR_OUT_DIR`.

## Results go to out2/ (not committed)
Per benchmark: `out2/<bench>/<variant>/{prog, opt.ll, tprr_map.json, remarks.yaml}`, `attribution.json`,
`rollback_report.json`, `monitor.json`; summary table in `out2/summary.md`. A copy of the measured
results used for Review 2 is in `results/`. The knowledge base (`knowledge/tprr_kb.json`) is kept across runs
and is meant to be shared: it ships seeded with one x86 machine's results.

## Concepts
- Region: a loop nest (identified by the source location of its loop header) or the loop-free part of a function. Timing, attribution and rollback work on the outermost monitored loop of each nest.
- Transformation: one tracked LLVM pass family (T1 inline, T2 licm, T3 loop-vectorize, T4 loop-unroll (+full unroll), T5 slp-vectorize), inside the normal `default<O3>` pipeline.
- Provenance: which transformations changed a region, in pipeline order. A stamp is *direct* when the pass transformed that loop and *inherited* when the loop was cloned because a pass transformed an enclosing loop.
- Region time is compared as total time in the region per run, not per probe entry, because LLVM may split one loop into several copies (vector body + remainder).

## v1 (Review 1) files
| File | Role |
|---|---|
| regions/*.c, driver.c | Review 1 regions (kernel, stencil, guarded) and their driver |
| tprr_track.py, tprr_core.py, tprr_attribute.py, tprr_rollback.py | Python wrapper prototype: one opt invocation per pass, function-level provenance, 2^4 full factorial |
| kernel.c, tprr_ablate.py | Original Review 1 demo (single kernel, leave-one-out) |

## Known limits (see TASKS.md)
Monitor overhead not yet measured across the full suite; hot-swap has no automatic undo/decision log yet;
evaluation covers 6 PolyBench kernels; CPU frequency cannot be fixed inside VMs/WSL. Correctness is checked
on the test inputs only (PolyBench: one input, 2-decimal dump). Cross-CPU transfer is only as good as the
CPUs already in the knowledge base; `TPRR_KB=0` tests everything.
#   T r a n s f o r m a t i o n - P r o v e n a n c e - B a s e d - R u n t i m e  
 