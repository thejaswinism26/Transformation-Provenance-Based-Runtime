#!/usr/bin/env python3
"""TPRR stage 2: runtime monitor + attribution engine.
 1. Monitor   : measure every region in-process (ns per call).
 2. Attribute : full factorial over the transformations (2^4 = 16 variants):
                individual effect, pairwise interactions, best subset.
                Variants whose final code is IDENTICAL are pooled (provenance-based pruning).
 3. Decide    : bootstrap confidence interval; roll back only if the gain is real.
usage: python3 tprr_attribute.py [n=4096] [reps=20000] [runs=15] [mode=0]
  mode 0: input where the guarded branch is never taken; mode 1: always taken"""
import sys, json, itertools, hashlib, re, os
import tprr_core as C

N     = int(sys.argv[1]) if len(sys.argv) > 1 else 4096
REPS  = int(sys.argv[2]) if len(sys.argv) > 2 else 20000
RUNS  = int(sys.argv[3]) if len(sys.argv) > 3 else 15
MODE  = int(sys.argv[4]) if len(sys.argv) > 4 else 0
MIN_GAIN = 1.03            # a change must be >3% faster to matter (noise floor)

def subsets():             # each subset = the set of transformations that are DISABLED
    for mask in range(1 << len(C.IDS)):
        yield frozenset(t for i, t in enumerate(C.IDS) if mask >> i & 1)

def label(skip):
    return C.tag_of(skip)

def code_hash(region, skip):
    text = open(C.build_region(region, skip)[2]).read()
    return hashlib.sha1(re.sub(r";[^\n]*", "", text).encode()).hexdigest()

print(f"Building {2**len(C.IDS)} variants of {len(C.REGIONS)} regions ...")
exes = {label(s): C.build_exe({r: set(s) for r in C.REGIONS}, label(s)) for s in subsets()}
print(f"Measuring: n={N}, reps={REPS}, mode={MODE}, {RUNS} interleaved runs per variant ...\n")
data = C.measure(exes, N, REPS, RUNS, MODE)

ALL, NONE = frozenset(), frozenset(C.IDS)
report = {"workload": {"n": N, "reps": REPS, "runs": RUNS, "mode": MODE}, "regions": {}}

for region in C.REGIONS:
    # ---- pool variants that produced identical code for this region --------
    hashes = {s: code_hash(region, s) for s in subsets()}
    groups = {}
    for s, h in hashes.items():
        groups.setdefault(h, []).append(s)
    def samples(skip):
        return [v for s in groups[hashes[frozenset(skip)]] for v in data[label(s)][region]]
    t = lambda skip: C.med(samples(skip))

    applied = sorted({p["id"] for p in C.build_region(region, ALL)[1].get(region, []) if "event" not in p})
    entry = {"transformations_that_changed_region": applied,
             "distinct_code_versions": len(groups)}
    print("=" * 68)
    print(f"REGION {region}")
    print("=" * 68)
    print(f"Provenance: changed by {applied or 'nothing'}  ->  "
          f"{len(groups)} distinct code versions out of 16 variants (identical ones pooled)")

    # ---- 1. runtime monitor ------------------------------------------------
    ratio = t(ALL) / t(NONE)
    print(f"Monitor   : unoptimized {t(NONE):9.1f} ns/call | all-on {t(ALL):9.1f} ns/call "
          f"| all-on = {t(NONE)/t(ALL):.2f}x speedup")
    entry.update(time_unoptimized_ns=t(NONE), time_all_on_ns=t(ALL))

    # ---- 2a. individual effect (leave-one-out) -----------------------------
    loo = {}
    print("\nIndividual effect (positive = helps, negative = harmful):")
    for tid in C.IDS:
        eff = (t({tid}) - t(ALL)) / t({tid}) * 100
        loo[tid] = eff
        note = "" if tid in applied else "   (never changed this region)"
        print(f"   {tid} {C.NAMES[tid]:15s} {eff:+7.1f}%{note}")
    entry["leave_one_out_pct"] = loo

    # ---- 2b. pairwise interactions -----------------------------------------
    print("\nInteractions (does Ti help more when Tj is on or off?):")
    inter = []
    for ti, tj in itertools.permutations(C.IDS, 2):
        with_j = t({ti}) / t(ALL)               # speedup from Ti while Tj is ON
        no_j   = t({ti, tj}) / t({tj})          # speedup from Ti while Tj is OFF
        if with_j / no_j > 1.25 or with_j / no_j < 0.8:
            inter.append({"i": ti, "j": tj, "speedup_with_j": with_j, "speedup_without_j": no_j})
            print(f"   {ti} {C.NAMES[ti]} gives {with_j:.2f}x when {tj} is on, but {no_j:.2f}x when {tj} is off")
    if not inter:
        print("   none significant")
    entry["interactions"] = inter

    # ---- 2c. best subset (exact, from the full factorial) ------------------
    best_t = min(t(x) for x in subsets())
    near = [x for x in subsets() if t(x) <= best_t * MIN_GAIN]
    chosen = min(near, key=lambda x: (len(x), t(x)))        # keep as many transformations as possible
    gain = t(ALL) / t(chosen)
    if chosen:
        lo, hi = C.ratio_ci(samples(ALL), samples(chosen))
    else:
        lo = hi = 1.0
    print(f"\nBest configuration (within 3% of optimum, keeping the most transformations):")
    print(f"   disable {sorted(chosen) or 'nothing'}  ->  {t(chosen):.1f} ns/call"
          + (f"  ({gain:.2f}x vs all-on, 95% CI {lo:.2f}-{hi:.2f})" if chosen else ""))

    # ---- 3. decision -------------------------------------------------------
    if chosen and gain > MIN_GAIN and lo > 1.0:
        rollback = set(chosen)
        status = "REGRESSING" if ratio > MIN_GAIN else "NET-POSITIVE BUT HAS A HARMFUL TRANSFORMATION"
        reason = f"{status}; gain {gain:.2f}x, CI excludes 1.0"
    elif chosen and gain > MIN_GAIN:
        rollback, status = set(), "INCONCLUSIVE"
        reason = "possible gain but confidence interval includes 1.0 -> keep everything"
    else:
        rollback, status = set(), "OK"
        reason = "no transformation is harmful -> keep everything"
    print(f"\nSTATUS  : {status}")
    print(f"DECISION: roll back {sorted(rollback) or 'nothing'}   ({reason})\n")
    entry.update(status=status, chosen_skip=sorted(chosen), gain_vs_all_on=gain, ci95=[lo, hi],
                 rollback=sorted(rollback), reason=reason,
                 median_ns_by_disabled_set={",".join(sorted(x)) or "nothing": t(x) for x in subsets()})
    report["regions"][region] = entry

# ---- baseline: offline autotuning = the best ONE configuration for the whole program
def total(x):
    return sum(C.med([v for s in [x] for v in data[label(s)][r]]) for r in C.REGIONS)
auto = min(subsets(), key=total)
report["offline_autotune_skip"] = sorted(auto)
print(f"Offline autotuning baseline (best single config for the whole program): disable {sorted(auto) or 'nothing'}")

os.makedirs(C.OUT, exist_ok=True)
json.dump(report, open(f"{C.OUT}/attribution.json", "w"), indent=2)
print(f"\nWrote {C.OUT}/attribution.json")
