#!/usr/bin/env python3
"""TPRR stage 3: selective rollback + comparison with the baselines on your slides.
Reads out/attribution.json (from tprr_attribute.py), rebuilds every region with only
the harmful transformations disabled, and compares:
   no rollback | whole-version rollback | offline autotuning | selective rollback (TPRR)
usage: python3 tprr_rollback.py [runs=15]"""
import sys, json, os
import tprr_core as C
from tprr_track import stamp

RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 15
rep = json.load(open(f"{C.OUT}/attribution.json"))
W = rep["workload"]
ALL, NONE = set(), set(C.IDS)

configs = {
    "no rollback (all on)":              {r: set(ALL) for r in C.REGIONS},
    "whole-version rollback":            {r: set(NONE) for r in C.REGIONS},
    "offline autotuning (1 global cfg)": {r: set(rep["offline_autotune_skip"]) for r in C.REGIONS},
    "SELECTIVE rollback (TPRR)":         {r: set(rep["regions"][r]["rollback"]) for r in C.REGIONS},
}
print(f"Workload: n={W['n']}, reps={W['reps']}, mode={W.get('mode',0)}; {RUNS} interleaved runs\n")
print("Selective rollback decisions (from attribution):")
for r in C.REGIONS:
    e = rep["regions"][r]
    print(f"   {r:8s} roll back {e['rollback'] or 'nothing'}   <- {e['reason']}")
print()

exes = {name: C.build_exe(cfg, "rb_" + str(i)) for i, (name, cfg) in enumerate(configs.items())}
data = C.measure(exes, W["n"], W["reps"], RUNS, W.get("mode", 0))

med = {n: {r: C.med(data[n][r]) for r in C.REGIONS} for n in configs}
total = {n: sum(med[n].values()) for n in configs}
base = total["whole-version rollback"]          # = fully unoptimized code

hdr = f"{'strategy':36s}" + "".join(f"{r:>11s}" for r in C.REGIONS) + f"{'total':>11s}{'speedup':>10s}"
print(hdr + "\n" + "-" * len(hdr))
for n in configs:
    print(f"{n:36s}" + "".join(f"{med[n][r]:11.1f}" for r in C.REGIONS)
          + f"{total[n]:11.1f}{base/total[n]:9.2f}x")
print("(times in ns per call; speedup is relative to fully unoptimized code)\n")

# ---- provenance AFTER rollback: what is actually in the final code ------------
sel = configs["SELECTIVE rollback (TPRR)"]
final = {}
print("Final provenance after selective rollback:")
for r in C.REGIONS:
    obj, prov, ll = C.build_region(r, sel[r])
    applied = sorted({p["id"] for p in prov.get(r, []) if "event" not in p})
    final[r] = {"transformations_in_final_code": applied, "rolled_back": sorted(sel[r])}
    stamp(ll, prov, f"{C.OUT}/stamped_selective_{r}.ll")
    print(f"   {r:8s} kept {applied or 'nothing'}   rolled back {sorted(sel[r]) or 'nothing'}")

best_other = min(total[n] for n in configs if not n.startswith("SELECTIVE"))
out = {"workload": W, "median_ns": med, "total_ns": total,
       "speedup_vs_unoptimized": {n: base / total[n] for n in configs},
       "selective_vs_best_baseline": best_other / total["SELECTIVE rollback (TPRR)"],
       "final_provenance": final}
json.dump(out, open(f"{C.OUT}/rollback_report.json", "w"), indent=2)
print(f"\nSelective rollback is {out['selective_vs_best_baseline']:.2f}x vs the best baseline.")
print(f"Wrote {C.OUT}/rollback_report.json and {C.OUT}/stamped_selective_<region>.ll")
