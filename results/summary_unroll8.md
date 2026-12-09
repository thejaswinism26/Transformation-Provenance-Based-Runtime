# TPRR results (measured)

| Kernel | Tagged loop regions | Timed regions | Flagged | Harmful pass | Gain after rollback | Selective vs best baseline |
|---|---|---|---|---|---|---|
| 2mm | 4 | 2 | 2 | licm, loop-unroll | +14%, +105% (program +57%) | 0.70x vs offline autotuning |
| gemm | 4 | 1 | 1 | loop-unroll | +447% (program +447%) | 1.00x vs offline autotuning |
| mix | 3 | 3 | 3 | inline, loop-unroll, loop-vectorize | +245%, +552%, +45% (program +369%) | 1.03x vs offline autotuning |
| regions | 3 | 3 | 1 | loop-vectorize | +273% (program +160%) | 1.85x vs offline autotuning |

Setup: x86-64 Linux, clang/LLVM 18, PolyBench/C 4.2.1 MEDIUM dataset, -O3 -march=native -unroll-count=8 -unroll-runtime -unroll-allow-partial -force-vector-width=4. Gain = region speedup from rebuilding with only the flagged pass off. n.s. = not significant (the 95% CI includes 0 or the effect is under 2%).
