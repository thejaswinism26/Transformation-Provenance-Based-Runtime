# Remaining work (put your name in brackets; work on your own branch, open a pull request)

Status after Review 2 (about 75%), plus six extensions (see README "Six extensions"):

| Work package | Done | Status |
|---|---|---|
| Provenance compiler | 100% | C++ plugin, 5 passes, loop + function regions, stamps re-applied, rollback rules |
| Provenance map | 100% | JSON + `.tprr` section, address ranges, params from remarks |
| Runtime monitor | 90% | probes, counters, sampling, noise protocol. Left: overhead study |
| Attribution engine | 85% | leave-one-out validated; pairwise coded, being tested on more kernels |
| Selective rollback | 45% | per-region rebuild + verification done; hot-swap steps 1-2 done |
| Evaluation & report | 30% | 4-strategy harness ready; 6 PolyBench kernels run; full runs pending |

1. [x] Loop-level regions: C++ LLVM pass plugin using PassInstrumentationCallbacks (plugin/TPRRPlugin.cpp).
2. [~] Hardware counters: perf_event_open per region + timer sampling done.
       TODO: measure monitor overhead over the full PolyBench suite (probes on vs off); optional PAPI backend.
3. [x] More passes: 5 tracked (inline, licm, loop-vectorize, loop-unroll, slp-vectorize); leave-one-out + top-3 pairs.
4. [~] PolyBench evaluation: 6 kernels (gemm, 2mm, syr2k, atax, jacobi-2d, seidel-2d), MEDIUM.
       TODO: all 30 kernels, LARGE dataset, run on a native (non-VM) machine with hardware counters.
5. [~] Hot-swap: rebuild function as .so + dlopen + trampoline done (tprr_hotswap.py).
       TODO: re-monitor after the swap and undo automatically if not faster (runtime already has `undo`);
             make the plugin route calls to flagged functions through the trampoline automatically; ORC JIT (optional).
5b. [ ] Rollback fidelity: under forced unroll x8, 2mm region 2mm.c:89:3 with {T2,T4} rolled back per-region is
       4.25 ms vs 2.61 ms with the same passes off globally. Check whether loops created later in the pipeline
       (LV / unroll remainders) lose the hints, or inlining changes (compare the two maps). Also: when two passes
       are individually harmful, prefer the pair if it is not significantly worse (2mm.c:96:3 kept LICM).
5c. [ ] Apple Silicon (Docker on M1): harness timings of vectorized loops ~7x slower than direct runs of the
       same binary (gemm 34.8 ms vs 4.9 ms, cv 1.6%, so not noise); jacobi-2d unaffected. Not core pinning,
       env padding or -mcpu=native. Until fixed, measure on Linux/WSL x86.
5d. [x] Causal interaction diagnosis, minimal-change recovery, confidence-aware testing, cross-CPU transfer,
       regression memory, correctness gate (README "Six extensions").
       TODO: more test inputs for PolyBench (second dataset size); feature-based transfer to NEW loops (today
       transfer needs the same loop measured on another CPU); share one knowledge base across the team.
6. [ ] Feedback loop: re-monitor after rollback, log decisions, react when data changes
       (`TPRR_MODE=0` vs `1`: the same pass flips from harmful to helpful on the guarded regions).
7. [~] Measurement rigor: pinned core, warm-ups, 10 runs, median, env-size variation, bootstrap CIs done.
       TODO: randomize link order / code alignment; fix CPU frequency on the native machine (`--fix-freq`).
8. [ ] Report / paper / final slides (replace illustrative numbers with out2/summary.md).

Rules: do not commit out/, out2*/, build/ or secrets. Run ./run_review2.sh quick before every pull request.
