# Review 2: what was added (50% -> 75%) and how to present it

## 1. What changed

| Work package (slide 3) | Review 1 code (~50%) | Added for Review 2 | Files |
|---|---|---|---|
| Provenance compiler | Python runs `opt` once per pass, diffs whole functions | C++ LLVM 18 plugin; PassInstrumentation callbacks around every tracked pass inside the real `default<O3>` pipeline; loop + function regions; 5 passes (adds SLP); stamps re-applied at pipeline end; clones inherit stamps | `plugin/` |
| Provenance map | JSON, function level | Region id = source location of the loop header; params (vf, interleave, unroll factor) from remarks; address ranges from DWARF; embedded in `.tprr` section | `tprr_build.py` |
| Runtime monitor | In-process timing in the driver | Probes inserted by the plugin (TSC); `perf_event_open` counters; timer-driven PC sampling mapped through the map; noise protocol (pinning, warm-ups, 10 runs, median, env-size variation) | `runtime/tprr_rt.c`, `tprr_monitor.py` |
| Attribution engine | Full factorial 2^4 | Leave-one-out + pairs among top-3 suspects (9 builds/region instead of 32); harm and interaction formulas from slide 8; bootstrap CI; >2% rule; identical-code pooling | `tprr_attribution.py` |
| Selective rollback | Whole-function rebuild with passes off | Per-loop-nest rollback with the exact mechanisms of slide 10; provenance check that the pass no longer acts on the loop and every other pass is replayed; 4-strategy comparison | `tprr_selective.py` |
| Hot-swap (in progress) | none | Steps 1-2 of slide 10: rebuild function as `.so`, `dlopen` + trampoline at a safe point. Steps 3-4 left for Review 3 | `runtime/tprr_swap.*`, `tprr_hotswap.py` |
| Evaluation | synthetic regions | 6 PolyBench kernels + micro + Review 1 regions, both `-O3` and the Review 1 forced unroll x8 profile | `run_review2.sh`, `results/` |

The Review 1 scripts (`tprr_track.py`, `tprr_attribute.py`, `tprr_rollback.py`, `run_all.sh`, `regions/`) are unchanged and still run.

## 1b. The six extensions, in simple words (and where they show in the output)

| # | Simple version (say this) | Where to point in the output |
|---|---|---|
| 1 Causal interaction diagnosis | "We don't only say *which* trick is bad. We say *why*: is it bad on its own, bad only together with another trick, or only bad as a pair? And our history tells us when one trick *enables* another (inlining enables vectorization)." | Stage 3, lines under **Causal diagnosis:** - `cause : T3 hurts ON ITS OWN`, `enabling : T1 (inline) -> T3, T4` |
| 2 Minimal-change recovery | "We fix with the fewest changes. If a fix gives less than 2% of the time, we don't bother." | Stage 4, **Minimal-change recovery:** `KEEP ... recovers 100% of the achievable gain`, `-> 1 change ... (whole-version rollback turns off 5 passes everywhere)` |
| 3 Confidence-aware | "Before testing, we predict. If the prediction is clearly good or clearly bad even with its error bar, we decide without testing. If unsure, we test." | Stage 3, `Phase 1: measuring 3 of 5 ... (decided without a test: ...)` and lines ending `NOT TESTED: ...` |
| 4 Cross-architecture transfer | "Results from one CPU help another CPU. The more different the CPU, the bigger the error bar we add, so only strong results are reused." | Lines `NOT TESTED: transfer: same ISA ... from Intel(R) Xeon ... (+-21 pts added)` (first run on a new laptop) |
| 5 Regression memory | "We keep a diary of every experiment. Next time we don't repeat it, and we never retry a fix that failed." | `NOT TESTED: memory: this CPU, <date>` (second run), `Confidence-aware testing: ... runs saved`, and the last section **Knowledge base** |
| 6 Correctness-constrained | "A faster program that gives a wrong answer is rejected. We compare outputs with the reference on several inputs." | `Correctness gate: 7/7 variants produce output identical ...` and **Stage 6**: the fake fast-but-wrong version is `REJECTED`, the real fix is chosen |

**One line for all six:** "TPRR now explains *why* a loop got slower, fixes it with the fewest changes, never accepts a
wrong answer, and learns from every experiment, even across different CPUs, so it tests less each time."

What already existed in v2 and was extended (not re-done): the pairwise interaction numbers (now turned into a
cause), and the per-loop smallest rollback (now a program-level minimal change set). Features 3-6 are new.

To show memory (5) live: run `python3 tprr_attribution.py mix` twice; the second time T3 and several pairs say
`NOT TESTED: memory: this CPU` and the last line shows how many runs were saved.

## 2. How to merge it into the repo
1. `git checkout -b review2-v2`, copy this folder over the repo, `./setup.sh`, `./run_review2.sh quick`.
2. Commit in pieces so each teammate's part is reviewable, e.g.
   `plugin: provenance compiler`, `map: tprr_build.py + .tprr section`, `runtime monitor`,
   `attribution v2`, `selective rollback + baselines`, `hot-swap prototype`, `docs + results`.
3. Open a pull request (TASKS.md rule). Do not commit `out2*/` or `build/` (`.gitignore` covers them).

## 3. Five-minute live demo
```
./run_review2.sh quick                               # whole pipeline, ~1 min
python3 tprr_build.py gemm                           # slide 5-6: map, stamps, vf/factor, addresses
grep -m3 "tprr.prov" out2/gemm/off_nothing/opt.ll    # stamps inside the IR
python3 tprr_monitor.py gemm                         # slide 7: protocol, counters, sampling
python3 tprr_attribution.py mix                      # slide 8: harm, top-3, interactions, decision
python3 tprr_selective.py mix                        # slide 10: rollback check + 4 strategies
python3 tprr_hotswap.py                              # slide 10 right: swap into the running program
```

## 4. Measured results (this sandbox: 2-core Xeon VM, no hardware PMU)

Plain `-O3`, all 8 benchmarks, final code with the six extensions (`results/summary_o3.md`, log
`results/review2_o3.log`):
- `mix` (micro): vectorization flagged only for `region_guard` (cause: on its own, +82% with or without inlining),
  kept for the two loops it speeds up 4-8x. 1 change. Selective rollback **2.04x vs the best single global config**.
- Review 1 regions: T3 flagged on `guarded`; provenance shows inlining enables vectorization and unrolling of
  `kernel`; 1 change; **1.88x** vs offline autotuning.
- PolyBench (gemm, 2mm, syr2k, atax, jacobi-2d, seidel-2d): no transformation significantly harmful, 0 changes,
  0.97-1.00x (within noise). Valid result: TPRR does no harm when the compiler is right.
- Correctness gate: every variant of every benchmark identical to the reference; self-test rejects the fake
  faster-but-wrong build (it matches on input 0 and fails on input 1).
- Hot-swap: `region_guard` swapped into the running program, 10.9 -> 1.9 us per call (**5.8x**), no restart.
- Knowledge base: 78 results from this machine ship in `knowledge/tprr_kb.json`, so the first run on another
  laptop already uses cross-CPU transfer; a second run on the same laptop uses its own memory.

Your friend's Windows laptop (earlier code, full run): mix 2.45x, Review 1 regions 2.01x vs the best global
setting; syr2k vectorization harmful there (+326%) but not here - same code, different CPU, different culprit.

Review 1 profile, unroll x8 + vf 4 forced (`results/summary_unroll8.md`; stopped after 4 benchmarks to save time,
run `./run_review2.sh full unroll8` for the rest):
- gemm: **T4 loop-unroll flagged (+80%)**; rolling it back makes gemm 5.5x faster (11.2 -> 2.05 ms). This is the
  real version of the slide 9 story.
- Review 1 regions: 1.85x vs offline autotuning. mix: 1.03x.
- 2mm: **0.70x vs offline autotuning** (selective still beats no rollback, 12.6 -> 8.1 ms). Two honest reasons:
  (a) on region 96:3 the pair estimate said LICM-off adds nothing once unroll is off, so LICM was kept (noise);
  (b) on region 89:3 the per-region hints (unroll.disable + LICM skip) gave 4.25 ms while switching the same two
  passes off globally gave 2.61 ms. Per-region rollback does not yet reproduce the global switch-off exactly
  under forced unrolling. Open item for Review 3 (TASKS.md), consistent with "selective rollback 45%".

## 5. Slides to update before presenting
- **Slide 7**: say "`perf_event_open` counters (the interface perf and PAPI use)"; frequency is fixed with
  `--fix-freq` on native Linux only (VMs/WSL do not expose it), so we rely on medians + CIs there.
- **Slide 9**: replace the illustrative gemm table with real numbers (unroll x8 gemm, or `mix`/`region_guard`).
- **Slide 11**: replace the illustrative table with `results/summary_o3.md` (+ the unroll x8 table). Keep the
  honest line: at plain `-O3` no PolyBench kernel had a harmful pass on our machine.
- **Slide 13** (problems we hit), two real ones worth adding:
  - *Loop copies*: LLVM splits one loop into vector body + remainder; timing per probe entry was misleading
    (it once produced a false "unroll hurts stencil"). Fix: compare total time in the region per run.
  - *Compile-time cost*: with unroll x8 the plugin made `opt` 15x slower. Fix: use `PreservedAnalyses` to skip
    no-op pass runs and cache fingerprints of unchanged functions (verified identical stamps with `TPRR_PARANOID=1`).
- If you run on a native Linux laptop, rerun `./run_review2.sh full` and use those numbers instead (hardware
  counters will then show cycles / L1-I misses, which supports the "unroll x8 raises I-cache misses" claim).

## 6. Likely questions
- *Why source location as the region id?* It survives rebuilds, inlining (DILocation scope) and cloning, so the
  same loop has the same id in every variant; clones of a loop share it, which gives the "union of parents" rule.
- *Why re-apply stamps at the end?* Passes drop unknown metadata; the plugin keeps stamps in memory and writes
  them back as `!tprr.prov` on functions and loop latches after the last pass.
- *Direct vs inherited stamp?* Direct = the pass transformed this loop (remark at its location). Inherited = the loop
  was cloned because an enclosing loop was transformed. Rollback must remove the direct one; the check says so.
- *Why not the full factorial?* 2^5 = 32 builds per region; leave-one-out + top-3 pairs = 9 and still measures
  interactions where they matter.
- *How do you avoid noise fooling you?* Pinned core, warm-ups, 10 interleaved shuffled runs, env-size variation,
  medians, bootstrap CI that must exclude 0, >2% threshold, and pooling of variants whose code is identical.
- *Why can the hot-swap only happen at a safe point?* `dlopen` is not async-signal-safe; the signal only sets a flag.
- *Is skipping tests (knowledge base) safe?* We skip only when the predicted interval is clear of the 2% threshold
  even after widening it for CPU differences; every rollback we apply is still measured in Stage 4, and if it does
  not help it is remembered as a failure. `TPRR_KB=0` turns it off.
- *How do you know a pass "enables" another?* Provenance: switch the pass off and look at which other stamps
  disappear from that loop. That is a mechanism, not a guess from timing.
- *How strong is the correctness check?* It compares the full output on the test inputs (2 inputs for the micro
  benchmarks, PolyBench's standard dump). It cannot prove correctness for all inputs; the self-test shows why
  several inputs matter (the wrong version matches on input 0 and fails on input 1).
