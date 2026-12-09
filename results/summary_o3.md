# TPRR results (measured)

| Kernel | Timed loops | Flagged | Harmful pass (cause) | Changes | Gain after rollback | Selective vs best baseline | Output check |
|---|---|---|---|---|---|---|---|
| 2mm | 2 | 0 | none (loop-unroll +0.6%, n.s.) | 0 | no rollback | 1.00x vs no rollback | identical |
| atax | 1 | 0 | none (loop-unroll +2.5%, n.s.) | 0 | no rollback | 0.97x vs offline autotuning | identical |
| gemm | 1 | 0 | none (inline +2.6%, n.s.) | 0 | no rollback | 0.99x vs offline autotuning | identical |
| jacobi-2d | 1 | 0 | none (licm +6.0%, n.s.) | 0 | no rollback | 0.99x vs offline autotuning | identical |
| mix | 3 | 1 | loop-vectorize (on its own) | 1 | +393% (program +283%) | 2.04x vs offline autotuning | identical |
| regions | 3 | 1 | loop-vectorize (on its own) | 1 | +138% (program +105%) | 1.88x vs offline autotuning | identical |
| seidel-2d | 1 | 0 | none (inline +0.8%, n.s.) | 0 | no rollback | 1.00x vs offline autotuning | identical |
| syr2k | 1 | 0 | none | 0 | no rollback | 0.97x vs offline autotuning | identical |

Setup: clang/LLVM 18, PolyBench/C 4.2.1 MEDIUM dataset, -O3 -march=native . Gain = region speedup from rebuilding with only the flagged pass off. Changes = (pass, loop) rollbacks applied by minimal-change recovery. n.s. = not significant (the 95% CI includes 0 or the effect is under 2%). Output check = correctness gate against the reference build.
