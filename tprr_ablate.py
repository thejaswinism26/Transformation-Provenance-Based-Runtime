#!/usr/bin/env python3
"""TPRR prototype, step 2: leave-one-out attribution by timing variants."""
import subprocess, statistics, time, sys, os
from tprr_track import run_pipeline, PIPELINE

def build_and_time(ll, exe, runs=7):
    subprocess.run(["llc-18", "-O2", "-relocation-model=pic", ll, "-o", exe + ".s"], check=True)
    subprocess.run(["clang-18", exe + ".s", "-o", exe], check=True)
    times = []
    for _ in range(runs):
        t = time.perf_counter()
        subprocess.run([exe], stdout=subprocess.DEVNULL, check=True)
        times.append(time.perf_counter() - t)
    return statistics.median(times)

src = sys.argv[1] if len(sys.argv) > 1 else "kernel.ll"
ids = [p[0] for p in PIPELINE]
results = {}
for label, skip in [("none (prep only)", ids), ("ALL on", [])] + [(f"all except {t}", [t]) for t in ids]:
    tag = label.replace(" ", "_").replace("(", "").replace(")", "")
    final, _ = run_pipeline(src, f"out/var_{tag}", skip=skip)
    results[label] = build_and_time(final, f"out/exe_{tag}")
    print(f"{label:20s} {results[label]*1000:8.1f} ms")

base, allon = results["none (prep only)"], results["ALL on"]
print(f"\nSpeedup of ALL on vs none: {base/allon:.2f}x\n")
print("Attribution (positive = transformation helps, negative = harmful):")
for t, name in [(p[0], p[1]) for p in PIPELINE]:
    without = results[f"all except {t}"]
    eff = (without - allon) / without * 100
    verdict = "ROLL BACK" if eff < -3 else "keep"
    print(f"  {t} {name:15s} {eff:+6.1f}%   {verdict}")