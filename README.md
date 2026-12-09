# Transformation Provenance-Based Runtime Rollback (TPRR)

This project was developed to study how compiler optimizations affect the runtime of different parts of a program using LLVM 18.

Optimizations such as loop unrolling and vectorization do not always make a program faster. An optimization may improve one loop but slow down another. Disabling the entire optimization pass would also remove its benefits from other parts of the program.

The idea behind TPRR is to track which transformations were applied to each region of code, measure their effect on execution time and selectively disable the ones causing a slowdown.

## How it works

1. An LLVM instrumentation plugin records the transformations applied to each loop or function, along with their parameters and order of application.
2. The transformation history is mapped to source regions using a JSON provenance map.
3. Each region is profiled to measure its execution time. Hardware performance counters can also be used when available.
4. Leave-one-out testing is used to measure the effect of disabling individual passes. Pairwise testing is used to study interactions between suspected passes.
5. A transformation is considered for rollback if the improvement exceeds 2% and the 95% confidence interval excludes zero.
6. The affected region is rebuilt with the selected transformation disabled. Its output is compared with the reference before accepting the change.

The testing approach uses up to 9 configurations for initial diagnosis instead of testing all 32 possible combinations of the five passes. Additional builds are used to validate the rollback.

## Optimizations tracked

- Function inlining
- Loop invariant code motion (LICM)
- Loop vectorization
- Loop unrolling
- SLP vectorization

The project also stores previous regression results to help decide which configurations need to be tested again. A separate hot-swap prototype uses shared libraries and trampoline pointers to replace a function during execution.

## Results

We tested the approach using LLVM 18, PolyBench/C 4.2.1 and custom microbenchmarks on a two-core Xeon VM.

| Workload | Observed result |
| --- | --- |
| GEMM with forced loop unrolling | 11.2 ms to 2.05 ms (5.46x speedup) |
| Mixed vectorization workload | 2.04x speedup over offline autotuning |
| Region-based microbenchmark | 1.88x speedup over offline autotuning |
| Hot-swap demo | 10.9 to 1.9 microseconds per call |
| Six PolyBench kernels with standard -O3 | No significant rollback required |

All reported benchmark variants matched the reference outputs for the tested inputs. Not every workload benefited from selective rollback. In particular, the forced-unrolling 2mm workload performed worse than offline autotuning.

## Tools used

LLVM/Clang 18, LLVM IR, Linux performance monitoring, JSON, ELF/DWARF metadata and PolyBench/C.

## Limitations

Most of the testing was done on a VM without access to hardware performance counters. Further testing on native hardware and a larger set of benchmarks is needed. Output validation is limited to the inputs tested and does not prove correctness for every possible input. The hot-swap prototype also does not yet automatically re-profile or undo a replacement if it performs worse.

## Contributors

- Thejaswini SM
- Ashmita
- Jeevika S

## References

- [LLVM documentation](https://llvm.org/docs/)
- [Writing an LLVM pass](https://llvm.org/docs/WritingAnLLVMNewPMPass.html)
- [PolyBench/C](https://www.cs.ucla.edu/~pouchet/software/polybench/)
- [Linux perf_event_open](https://man7.org/linux/man-pages/man2/perf_event_open.2.html)
