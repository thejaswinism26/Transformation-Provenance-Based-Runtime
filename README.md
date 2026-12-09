# Transformation Provenance-Based Runtime Rollback (TPRR)

This project was developed to study how compiler optimizations affect the runtime of different parts of a program using LLVM 18.

Optimizations such as loop unrolling and vectorization do not always make a program faster. An optimization may improve one loop but slow down another. Disabling the entire optimization pass would also remove its benefits from other parts of the program.

The idea behind TPRR is to track which transformations were applied to each region of code, measure their effect on execution time and selectively disable the ones causing a slowdown.

## What I learnt from this project

- Working with Bash and Linux command-line tools to build programs, run benchmarks and automate repeated tests.
- Understanding the LLVM compilation pipeline, intermediate representation (IR) and how optimization passes transform code.
- Studying loop unrolling, vectorization, inlining and LICM, and why their performance benefits depend on the workload.
- Runtime profiling and performance regression analysis using region-level timing and performance counters where available.
- Using repeated measurements, bootstrap confidence intervals and controlled experiments to distinguish actual improvements from noise.
- Understanding shared libraries, dynamic loading and function hot-swapping.
- Validating program outputs after optimization changes and comparing results against benchmark baselines.

## Architecture

```mermaid
flowchart TD
    A[LLVM optimization pipeline] --> B[Record transformations and region IDs]
    B --> C[Build provenance map]
    C --> D[Runtime profiling]
    D --> E[Leave-one-out and pairwise testing]
    E --> F{Significant slowdown?}
    F -->|No| G[Keep original optimizations]
    F -->|Yes| H[Rebuild affected region]
    H --> I[Validate provenance and output]
    I --> J{Validation passed?}
    J -->|Yes| K[Accept selective rollback]
    J -->|No| G
```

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

## Main features

- **Region-level provenance:** Tracks the optimization history of individual loops and functions using stable source locations, rather than treating the entire program as one unit.
- **Pass interaction analysis:** Tests whether a slowdown comes from an individual optimization or a combination of passes.
- **Selective rollback:** Disables harmful transformations in the affected region while retaining useful optimizations elsewhere.
- **Statistical testing:** Uses repeated measurements and confidence intervals to avoid reacting to timing noise.
- **Correctness checks:** Rejects variants whose outputs differ from the reference for the tested inputs.
- **Regression memory:** Stores previous results to reduce unnecessary testing. Reuse across different hardware requires further validation.
- **Runtime hot-swap:** A separate prototype replaces a flagged function using a shared library and a trampoline pointer.

## Regression detection

For a transformation T, its measured harm is calculated as:

```
H(T) = time(all passes) - time(all passes except T)
```

A positive value means the region ran faster without that transformation. To study interactions between two passes, the project also measures the configuration with both disabled:

```
I(T1, T2) = time(all) - time(without T1)
            - time(without T2) + time(without both)
```

The measurements use the median runtime and bootstrap confidence intervals. The testing procedure includes three warm-up runs followed by ten measurements.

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

## What makes this approach different

Compiler flags generally enable or disable an optimization across the compilation unit. Offline autotuning searches for configurations that perform well. TPRR instead uses the transformation history and runtime measurements to identify which pass is causing a regression in a particular region. This makes it possible to explain why a rollback was selected and avoid removing optimizations that are still useful elsewhere.

The goal is not to replace LLVM's optimization pipeline, but to diagnose cases where its transformations produce unexpected performance regressions.

## Tools used

LLVM/Clang 18, LLVM IR, Linux performance monitoring, JSON, ELF/DWARF metadata and PolyBench/C.

## Limitations

Most of the testing was done on a VM without access to hardware performance counters. Further testing on native hardware and a larger set of benchmarks is needed. Output validation is limited to the inputs tested and does not prove correctness for every possible input. The hot-swap prototype also does not yet automatically re-profile or undo a replacement if it performs worse.

## Future work

- Test all 30 PolyBench kernels on native hardware with hardware performance counters.
- Measure instrumentation overhead across the benchmark suite.
- Improve rollback accuracy for cloned and transformed loops.
- Expand output validation with randomized inputs and different dataset sizes.
- Add automatic re-profiling and reversal of unsuccessful hot-swaps.
- Improve reuse of regression data across unseen loops and CPU architectures.

## References

- [LLVM documentation](https://llvm.org/docs/)
- [Writing an LLVM pass](https://llvm.org/docs/WritingAnLLVMNewPMPass.html)
- [PolyBench/C](https://www.cs.ucla.edu/~pouchet/software/polybench/)
- [Linux perf_event_open](https://man7.org/linux/man-pages/man2/perf_event_open.2.html)
