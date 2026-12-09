#!/usr/bin/env python3
"""TPRR v2 - selective rollback + comparison against the three baselines.

Reads out2/<bench>/attribution.json and rebuilds the program with ONLY the harmful
transformation switched off, and only for the flagged region. Every other
transformation on that region is replayed unchanged:

    transformation   how it is switched off for one region
    loop-unroll      llvm.loop.unroll.disable on that loop nest
    loop-vectorize   llvm.loop.vectorize.enable = false on that loop nest
    inline           noinline on the call sites that bring the region in
    licm             the plugin skips LICM on loops of that nest
    slp-vectorize    the plugin skips SLP on the function holding the region

Minimal-change recovery (feature 2): of all the per-region rollbacks the attribution found,
apply the fewest that recover the achievable gain - a change is added only while the gain still
missing is more than 2% of the time in the monitored loops. Rollbacks that the regression memory
says did not help on this CPU before are not tried again.

Correctness gate (feature 6): the final build must produce output identical to the reference,
otherwise it is rejected and the program keeps the all-on build.

Then it verifies the rollback through provenance, compares four strategies (interleaved,
same protocol) and stores each rollback's real gain in the knowledge base:
    no rollback | whole-version rollback | offline autotuning | selective (TPRR)

usage: python3 tprr_selective.py <bench> [--runs 10] [--warmup 3] [--no-kb]
       python3 tprr_selective.py --summary          (table over every benchmark run)
"""
import argparse, glob, json, os
import tprr_build as B
import tprr_monitor as M
import tprr_correctness as C
from tprr_kb import KB

THRESH = 2.0


def minimal_change(att, kb, bench, say):
    """Feature 2: fewest per-region rollbacks that recover the achievable gain."""
    regs = att["regions"]
    t_all = sum(e["time_all_on_ns"] for e in regs.values())
    cands = []
    for rid, e in regs.items():
        if not e["rollback"]:
            continue
        cfg = "+".join(e["rollback"])
        cands.append({"region": rid, "rules": e["rules"], "passes": e["rollback"], "config": cfg,
                      "gain_ns": e["time_all_on_ns"] * e["expected_gain_pct"] / 100,
                      "failed_before": kb.known_failure(bench, rid, "rollback", cfg)})
    usable = sorted([c for c in cands if not c["failed_before"]], key=lambda c: -c["gain_ns"])
    achievable = sum(c["gain_ns"] for c in usable)
    keep, acc = [], 0.0
    for c in usable:
        if achievable - acc <= THRESH / 100 * t_all:
            c["why"] = f"would add {c['gain_ns'] / 1e3:,.1f} us ({c['gain_ns'] / t_all * 100:.1f}% of monitored time), " \
                       "below the 2% threshold"
            continue
        keep.append(c)
        acc += c["gain_ns"]
    if cands:
        say(f"Minimal-change recovery: {len(cands)} candidate change(s); achievable gain "
            f"{achievable / 1e3:,.1f} us = {achievable / t_all * 100:.1f}% of the time in monitored loops")
        for c in cands:
            if c in keep:
                say(f"   KEEP  {'; '.join(c['rules']):34s} recovers {c['gain_ns'] / 1e3:,.1f} us "
                    f"({c['gain_ns'] / achievable * 100 if achievable else 0:.1f}% of the achievable gain)")
            elif c["failed_before"]:
                fb = c["failed_before"]
                say(f"   SKIP  {'; '.join(c['rules']):34s} regression memory: tried on this CPU on {fb['when']}, "
                    f"real gain {fb['effect_pct']:+.1f}% (did not help)")
            else:
                say(f"   SKIP  {'; '.join(c['rules']):34s} {c['why']}")
        n_changes = sum(len(c["passes"]) for c in keep)
        auto = att["offline_autotune"]["best_global_config_disables"]
        say(f"   -> {n_changes} change(s) on {len(keep)} loop(s) recover "
            f"{acc / achievable * 100 if achievable else 100:.1f}% of the achievable gain   (whole-version rollback "
            f"turns off {len(B.IDS)} passes everywhere; autotuning turns off {len(auto)} pass(es) everywhere)\n")
    return keep, cands, (acc / achievable if achievable else 1.0)


def selective(bench, runs=M.RUNS, warmup=M.WARMUP, runner=None, quiet=False, use_kb=True):
    say = (lambda *x, **k: None) if quiet else print
    R = runner or M.Runner()
    kb = KB(enabled=use_kb)
    att = json.load(open(os.path.join(B.bench_dir(bench), "attribution.json")))
    auto = att["offline_autotune"]["best_global_config_disables"]

    say("Selective rollback decisions (from attribution):")
    for rid, e in att["regions"].items():
        cause = e.get("diagnosis", {}).get("kind", "")
        say(f"   {rid:22s} roll back {(','.join(e['rollback']) or 'nothing'):<12} {e['status']}"
            + (f"   (cause: {cause})" if e["rollback"] and cause else ""))
    keep, cands, recovered = minimal_change(att, kb, bench, say)
    rules = [x for c in keep for x in c["rules"]]
    applied_regions = {c["region"]: c for c in keep}
    say(f"Rules passed to the plugin: {'; '.join(rules) or '(none)'}\n")

    builds = {
        "no rollback (all on)":              B.build(bench),
        "whole-version rollback":            B.build(bench, disable=B.IDS, name="reference"),
        "offline autotuning (1 global cfg)": B.build(bench, disable=auto),
        "SELECTIVE rollback (TPRR)":         B.build(bench, rollback=rules) if rules else B.build(bench),
    }
    sel = "SELECTIVE rollback (TPRR)"
    gate = C.gate(builds, say=say, ref="whole-version rollback")
    if gate[sel]["ok"] is False:
        say("   -> the selective build is REJECTED: keeping the all-on build for this program")
        for c in keep:
            kb.record(bench, c["region"], "correctness", f"rollback:{c['config']}", None, None, "incorrect",
                      note=C.describe(gate[sel]))
        builds[sel] = builds["no rollback (all on)"]
        rules, keep, applied_regions = [], [], {}
    maps = {k: B.load_map(v) for k, v in builds.items()}
    sel_map, all_map = maps[sel], maps["no rollback (all on)"]

    # ---- provenance after rollback --------------------------------------------
    # A stamp can be *direct* (the pass transformed this loop: remark at the loop's
    # location, e.g. unroll factor / vector width) or *inherited* (the loop was cloned
    # because a pass transformed an enclosing loop). Rollback must remove the direct one.
    applied = {r["rule"]: r for r in sel_map.get("rollback_rules", [])}

    def direct(m, rid, t):
        for r in B.nest_members(m, rid):
            for x in r["transforms"]:
                if x["id"] != t:
                    continue
                if t == "T3" and "interleave" in x:
                    return True
                if t == "T4" and "factor" in x:
                    return True
            if t == "T1" and r.get("origin_func") and any(f != r["origin_func"] for f in r.get("funcs", [])):
                return True
        return False

    say("Provenance after selective rollback (whole loop nest):")
    verify = {}
    for rid, e in att["regions"].items():
        before = set(next((r["nest_transforms"] for r in all_map["regions"] if r["region"] == rid), []))
        after = set(next((r["nest_transforms"] for r in sel_map["regions"] if r["region"] == rid), []))
        rolled = set(e["rollback"]) if rid in applied_regions else set()
        checks = {}
        if rolled:
            for t, rule in zip(e["rollback"], e["rules"]):
                if t in ("T1", "T3", "T4"):
                    checks[t] = direct(all_map, rid, t) and not direct(sel_map, rid, t)
                else:  # T2 / T5 are enforced by the plugin at pass time
                    a = applied.get(rule, {})
                    checks[t] = a.get("skipped_runs", 0) > 0
        others_enabled = all(r.split("@")[0] in rolled for r in e["rules"]) if rolled else True
        stopped = sorted((before - after) - rolled)
        started = sorted((after - before) - rolled)
        inherited = sorted(t for t in rolled & after if checks.get(t))
        verify[rid] = {"before": sorted(before), "after": sorted(after), "rolled_back": sorted(rolled),
                       "rollback_effective": checks, "other_passes_still_enabled": others_enabled,
                       "knock_on": {"no_longer_applies": stopped, "now_applies": started},
                       "still_stamped_via_enclosing_loop": inherited}
        if not rolled:
            msg = "nothing rolled back" + (" (skipped by minimal-change)" if e["rollback"] else "")
        else:
            msg = (f"{'+'.join(sorted(rolled))} no longer acts on the nest" if all(checks.values())
                   else f"CHECK rollback of {sorted(rolled)}")
            msg += "; other passes still enabled"
        if inherited:
            msg += f"; {', '.join(inherited)} stamp only via cloning by an enclosing loop"
        if stopped or started:
            msg += ("; knock-on:" + (f" {','.join(stopped)} no longer applies" if stopped else "")
                    + (f" {','.join(started)} now applies" if started else ""))
        say(f"   {rid:22s} before {' '.join(sorted(before)) or '-':12s} after {' '.join(sorted(after)) or '-':12s} {msg}")
    say("Rule application reported by the plugin:")
    for r in sel_map.get("rollback_rules", []):
        n = {k: v for k, v in r.items() if k not in ("rule", "how")}
        say(f"   {r['rule']:28s} {r['how']}  {n}")

    # ---- measure the four strategies ------------------------------------------
    # Strategies that produced the very same binary are measured once (otherwise run-to-run
    # noise between identical binaries would show up as a fake difference).
    first = {}
    for k, v in builds.items():
        first.setdefault(os.path.realpath(v["exe"]), k)
    uniq = {k: builds[k]["exe"] for k in first.values()}
    dupes = [k for k in builds if k not in uniq]
    say(f"\nMeasuring {len(uniq)} distinct strategies ..."
        + (f"   ({', '.join(dupes)}: same binary as "
           f"{', '.join(sorted({first[os.path.realpath(builds[k]['exe'])] for k in dupes}))}, measured once)"
           if dupes else ""))
    data = R.measure(uniq, builds["no rollback (all on)"]["args"], runs, warmup, log=not quiet)
    for k in dupes:
        data[k] = data[first[os.path.realpath(builds[k]["exe"])]]
    regs = [r for r in att["regions"] if all(data[k].get(r) for k in builds)]
    med = {k: {r: M.med(data[k][r]) for r in regs} for k in builds}
    total = {k: sum(v.values()) for k, v in med.items()}
    base = total["whole-version rollback"]
    w = max(10, max(len(r) for r in regs) + 1) if regs else 10
    short = {r: r.replace(":loop", "") for r in regs}
    hdr = f"{'strategy':36s}" + "".join(f"{short[r]:>{w}s}" for r in regs) + f"{'total':>12s}{'speedup':>9s}"
    say(hdr + "\n" + "-" * len(hdr))
    for k in builds:
        say(f"{k:36s}" + "".join(f"{med[k].get(r, 0) / 1e3:{w},.1f}" for r in regs)
            + f"{total[k] / 1e3:12,.1f}{base / total[k]:8.2f}x")
    say("(median us spent in each region per run; speedup relative to whole-version rollback = tracked passes off)")

    same_exe = lambda a, b: os.path.realpath(builds[a]["exe"]) == os.path.realpath(builds[b]["exe"])
    best_other = min((k for k in builds if k != sel), key=lambda k: (total[k], not same_exe(k, sel)))
    lo, hi = M.boot_ci(lambda a, b: a / b, [
        [sum(x) for x in zip(*[data[best_other][r] for r in regs])],
        [sum(x) for x in zip(*[data[sel][r] for r in regs])]]) if regs else (1, 1)
    gain_region = {r: med["no rollback (all on)"][r] / med[sel][r] for r in regs if r in med[sel]}

    # ---- real gain of each applied rollback -> regression memory --------------
    realized = {}
    if applied_regions:
        say("Real gain of each applied rollback (stored in the knowledge base):")
    for rid, c in applied_regions.items():
        if rid not in regs:
            continue
        a_s, s_s = data["no rollback (all on)"][rid], data[sel][rid]
        g = (M.med(a_s) - M.med(s_s)) / M.med(a_s) * 100
        glo, ghi = M.boot_ci(lambda x, y: (x - y) / x * 100, [a_s, s_s])
        ok = g > THRESH and glo > 0
        realized[rid] = {"gain_pct": g, "ci95": [glo, ghi], "verdict": "confirmed" if ok else "no_gain"}
        kb.record(bench, rid, "rollback", c["config"], g, (glo, ghi), realized[rid]["verdict"], n=len(s_s),
                  all_on_ns=M.med(a_s))
        say(f"   {'; '.join(c['rules']):34s} {g:+7.1f}%  CI [{glo:+.1f}, {ghi:+.1f}]  "
            + ("confirmed" if ok else "NO GAIN -> remembered, will not be tried again on this CPU"))
    kb.save()

    out = {"benchmark": bench, "protocol": R.protocol(runs, warmup), "rules": rules,
           "autotune_disables": auto, "median_ns": med, "total_ns": total,
           "speedup_vs_whole_version_rollback": {k: base / total[k] for k in builds},
           "selective_vs_best_baseline": {"baseline": best_other,
                                          "speedup": total[best_other] / total[sel], "ci95": [lo, hi]},
           "region_gain_vs_no_rollback": gain_region,
           "minimal_change": {"changes": sum(len(c["passes"]) for c in keep), "loops": len(keep),
                              "candidates": len(cands), "recovered_fraction": recovered,
                              "skipped": [{"rules": c["rules"], "why": c.get("why") or "regression memory"}
                                          for c in cands if c not in keep]},
           "realized_gain": realized,
           "correctness": {k: {"ok": v["ok"], "inputs": v["inputs"]} for k, v in gate.items()},
           "provenance_check": verify,
           "binaries": {k: os.path.relpath(v["exe"], B.ROOT) for k, v in builds.items()}}
    json.dump(out, open(os.path.join(B.bench_dir(bench), "rollback_report.json"), "w"), indent=2)
    say(f"\nSelective rollback vs best baseline ({best_other}): "
        f"{total[best_other] / total[sel]:.2f}x  (95% CI {lo:.2f}-{hi:.2f})")
    say(f"Wrote {os.path.relpath(os.path.join(B.bench_dir(bench), 'rollback_report.json'), B.ROOT)}")
    return out


def summary():
    """Slide-11 style table from every benchmark that has been run."""
    rows = []
    for d in sorted(glob.glob(os.path.join(B.OUT, "*", "attribution.json"))):
        bench = os.path.basename(os.path.dirname(d))
        att = json.load(open(d))
        rb_p = os.path.join(os.path.dirname(d), "rollback_report.json")
        if not os.path.exists(rb_p):
            continue            # e.g. the hot-swap demo: attribution only
        rb = json.load(open(rb_p))
        flagged = {k: v for k, v in att["regions"].items() if v["rollback"]}
        applied = [k for k in flagged if k in rb.get("realized_gain", {})] if "realized_gain" in rb else list(flagged)
        cand = [(t, e["harm_pct"]) for v in att["regions"].values() for t, e in v["leave_one_out"].items()
                if e.get("harm_pct") is not None]
        if flagged:
            parts = []
            for v in flagged.values():
                k = v.get("diagnosis", {}).get("kind", "")
                k = {"single": "on its own", "conditional": "only with another pass",
                     "combination": "combination"}.get(k, k)
                parts.append("+".join(B.NAMES[t] for t in v["rollback"]) + (f" ({k})" if k else ""))
            top = ", ".join(sorted(set(parts)))
        elif cand:
            t, h = max(cand, key=lambda x: x[1])
            top = f"none ({B.NAMES[t]} {h:+.1f}%, n.s.)" if h > 0 else "none"
        else:
            top = "none"
        if applied:
            g = rb["region_gain_vs_no_rollback"]
            gain = ", ".join(f"{(g[k] - 1) * 100:+.0f}%" for k in applied if k in g)
            prog = (rb["total_ns"]["no rollback (all on)"] / rb["total_ns"]["SELECTIVE rollback (TPRR)"] - 1) * 100
            gain += f" (program {prog:+.0f}%)"
        else:
            gain = "no rollback"
        mc = rb.get("minimal_change", {})
        changes = f"{mc.get('changes', len(rb.get('rules', [])))}" + (
            f" of {mc.get('candidates')}" if mc.get("candidates", 0) > mc.get("loops", 0) else "")
        corr = rb.get("correctness", {})
        oks = [v["ok"] for v in corr.values() if v["ok"] is not None]
        check = "identical" if oks and all(oks) else ("REJECTED" if oks else "n/a")
        vs = f"{rb['selective_vs_best_baseline']['speedup']:.2f}x vs {rb['selective_vs_best_baseline']['baseline'].split(' (')[0]}"
        rows.append((bench, len(att["regions"]), len(flagged), top, changes, gain, vs, check))
    hdr = ("Kernel", "Timed loops", "Flagged", "Harmful pass (cause)", "Changes", "Gain after rollback",
           "Selective vs best baseline", "Output check")
    lines = ["| " + " | ".join(hdr) + " |", "|" + "---|" * len(hdr)]
    for r in rows:
        lines.append("| " + " | ".join(str(x) for x in r) + " |")
    text = "\n".join(lines)
    print(text)
    open(os.path.join(B.OUT, "summary.md"), "w").write(
        "# TPRR results (measured)\n\n" + text +
        f"\n\nSetup: clang/LLVM 18, PolyBench/C 4.2.1 {B.DATASET} dataset, "
        f"{' '.join(B.CFLAGS)} {' '.join(B.OPT_FLAGS)}. Gain = region speedup from rebuilding with only the "
        "flagged pass off. Changes = (pass, loop) rollbacks applied by minimal-change recovery. "
        "n.s. = not significant (the 95% CI includes 0 or the effect is under 2%). Output check = correctness "
        "gate against the reference build.\n")
    print(f"\nWrote {os.path.relpath(os.path.join(B.OUT, 'summary.md'), B.ROOT)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bench", nargs="?", default="mix")
    ap.add_argument("--runs", type=int, default=M.RUNS)
    ap.add_argument("--warmup", type=int, default=M.WARMUP)
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--no-kb", action="store_true")
    a = ap.parse_args()
    if a.summary:
        summary()
    else:
        selective(a.bench, a.runs, a.warmup, use_kb=not a.no_kb)
