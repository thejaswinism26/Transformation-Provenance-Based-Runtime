#!/usr/bin/env python3
"""TPRR shared library: build regions with chosen transformations,
link them with the driver, and measure per-region run time (runtime monitor)."""
import os, subprocess, statistics, random, sys
from tprr_track import run_pipeline, stamp, PIPELINE

IDS = [p[0] for p in PIPELINE]                 # ['T1','T2','T3','T4']
NAMES = {p[0]: p[1] for p in PIPELINE}
REGIONS = ["kernel", "stencil", "guarded"]     # one file per region in regions/
OUT = "out"

_cache = {}

def sh(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        sys.exit("command failed:\n" + " ".join(cmd) + "\n" + r.stderr)
    return r

def tag_of(skip):
    return "off_" + ("-".join(sorted(skip)) if skip else "nothing")

def ensure_ir(region):
    ll = f"regions/{region}.ll"
    if not os.path.exists(ll):
        sh(["clang-18", "-O1", "-Xclang", "-disable-llvm-passes",
            "-S", "-emit-llvm", f"regions/{region}.c", "-o", ll])
    return ll

def build_region(region, skip):
    """Apply every transformation EXCEPT those in `skip`.
    Returns (object file, provenance, final IR path)."""
    key = (region, frozenset(skip))
    if key in _cache:
        return _cache[key]
    d = f"{OUT}/ir/{region}__{tag_of(skip)}"
    final, prov = run_pipeline(ensure_ir(region), d, skip=tuple(skip))
    obj = f"{OUT}/obj/{region}__{tag_of(skip)}.o"
    os.makedirs(f"{OUT}/obj", exist_ok=True)
    sh(["llc-18", "-O2", "-relocation-model=pic", "-filetype=obj", final, "-o", obj])
    _cache[key] = (obj, prov, final)
    return _cache[key]

def build_exe(config, name):
    """config = {region: set of skipped transformation ids}"""
    os.makedirs(f"{OUT}/exe", exist_ok=True)
    if (not os.path.exists(f"{OUT}/driver.o")
            or os.path.getmtime("driver.c") > os.path.getmtime(f"{OUT}/driver.o")):
        sh(["clang-18", "-O2", "-c", "driver.c", "-o", f"{OUT}/driver.o"])
    objs = [build_region(r, config[r])[0] for r in REGIONS]
    exe = f"{OUT}/exe/{name}"
    sh(["clang-18", f"{OUT}/driver.o"] + objs + ["-o", exe])
    return exe

def run_once(exe, n, reps, mode=0):
    """Runtime monitor v1: the driver times each region in-process."""
    r = sh([exe, str(n), str(reps), str(mode)])
    return {l.split()[1]: float(l.split()[2]) for l in r.stdout.splitlines() if l.startswith("REGION")}

def measure(exes, n, reps, k, mode=0):
    """Round-robin repeated runs (interleaved, so drift hits all variants equally).
    exes = {label: path}. Returns {label: {region: [k samples in ns/call]}}"""
    data = {lab: {r: [] for r in REGIONS} for lab in exes}
    for _ in range(k):
        for lab, exe in exes.items():
            res = run_once(exe, n, reps, mode)
            for r in REGIONS:
                data[lab][r].append(res[r])
    return data

def med(x):
    return statistics.median(x)

def ratio_ci(a, b, iters=2000, seed=1):
    """95% bootstrap CI for median(a)/median(b)."""
    rnd = random.Random(seed)
    vals = sorted(med(rnd.choices(a, k=len(a))) / med(rnd.choices(b, k=len(b))) for _ in range(iters))
    return vals[int(0.025 * iters)], vals[int(0.975 * iters)]
