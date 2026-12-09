#!/usr/bin/env python3
"""TPRR v2 - attribution engine: which transformation slowed which region, and why?

  0 - Build + gate    : all-on, one pass off at a time (leave-one-out), reference.
                        Correctness gate (feature 6): a variant whose output differs from the
                        reference is rejected before it is ever measured.
  1 - Monitor         : all-on vs reference (pinned core, warm-ups, 10 runs, median, CI).
  2 - Plan the tests  : a leave-one-out variant is measured only if needed:
                          provenance  - if no monitored loop's code changes without the pass,
                                        its effect is exactly 0 (no test needed);
                          knowledge   - if memory (same CPU) or transfer (other CPUs) predicts
                                        the effect clear of the 2% threshold even with its
                                        uncertainty, decide without testing (features 3-5);
                          otherwise   - test it.
  3 - Pairs           : pairs among each region's top-3 suspects (same planning rule).
                        builds per region (n=5, k=3) = 1 + n + C(k,2) = 9, not 2^n = 32
  4 - Decide          : harmful = removing it speeds the region up by > 2% and the 95% CI
                        excludes 0. Smallest rollback within 2% of the best.
  5 - Causal diagnosis (feature 1): is the regression caused by one pass on its own, by a
                        pass only when another is also applied, or only by a combination?
                        Timing:     harm(Ti | Tj on) vs harm(Ti | Tj off), from the pair runs
                        Provenance: Tj enables Ti if, without Tj, Ti no longer acts on the loop
                        A pass that only "looks" harmful because it enables the real culprit is
                        reported as an enabler and kept.

  harm(Ti)    = t(all) - t(all \\ Ti)                         > 0  -> Ti slows the region
  I(Ti,Tj)    = t(all) - t(\\Ti) - t(\\Tj) + t(\\Ti,Tj)        != 0 -> Ti and Tj interact

usage: python3 tprr_attribution.py <bench> [--runs 10] [--warmup 3] [--no-kb]
writes out2/<bench>/attribution.json (read by tprr_selective.py) and updates the knowledge base
"""
import argparse, itertools, json, os
import tprr_build as B
import tprr_monitor as M
import tprr_correctness as C
from tprr_kb import KB

THRESH = 2.0          # percent
TOPK = 3


def nest_sig(m, region):
    return tuple(sorted((r["region"], r.get("final_hash", "")) for r in B.nest_members(m, region)
                        if r["present"]))


def nest_of(m, region):
    return set(next((r.get("nest_transforms", []) for r in m["regions"] if r["region"] == region), []))


def pct(a, b):
    return (a - b) / a * 100.0


def sig(v, ci):
    return v is not None and ci is not None and v > THRESH and ci[0] > 0


def verdict_of(v, ci):
    if sig(v, ci):
        return "harmful"
    if ci and ci[1] < -THRESH:
        return "helpful"
    return "neutral"


def diagnose(rid, loo, pair_samples, enables, rollback, gains=None):
    """Feature 1: causal interaction diagnosis for one region.
    gains = {"single": {t: %}, "pair": {"a+b": %}} measured in the same batch (for 'part of fix' lines)."""
    gains = gains or {"single": {}, "pair": {}}
    cond = {}
    for (a, b), S in pair_samples.items():          # S = samples of all, \a, \b, \a,b
        for x, y, i_on, i_off in ((a, b, (0, 1), (2, 3)), (b, a, (0, 2), (1, 3))):
            on = pct(M.med(S[i_on[0]]), M.med(S[i_on[1]]))
            on_ci = M.boot_ci(lambda p, q: pct(p, q), [S[i_on[0]], S[i_on[1]]])
            off = pct(M.med(S[i_off[0]]), M.med(S[i_off[1]]))
            off_ci = M.boot_ci(lambda p, q: pct(p, q), [S[i_off[0]], S[i_off[1]]])
            cond[(x, y)] = {"with": (on, on_ci), "without": (off, off_ci)}
    enabled_by = {}
    for u, lost in enables.items():
        for t in lost:
            enabled_by.setdefault(t, []).append(u)
    lines, kind, cause = [], "none", []
    harmful = [t for t, e in loo.items() if e.get("harmful")]
    if not rollback:
        if harmful:
            lines.append(f"harmful but not worth a change: {', '.join(harmful)} (within 2% of no rollback)")
        for u, lost in sorted(enables.items()):
            lines.append(f"enabling   : {u} ({B.NAMES[u]}) -> {', '.join(lost)}   (without {u}, "
                         f"{'these no longer apply' if len(lost) > 1 else 'it no longer applies'} to this loop: provenance)")
        return {"kind": "none", "cause": [], "lines": lines}
    single_harm = {t: sig(loo.get(t, {}).get("harm_pct"), loo.get(t, {}).get("ci95")) for t in rollback}
    if len(rollback) >= 2 and not any(single_harm.values()):
        kind, cause = "combination", list(rollback)
        lines.append(f"cause      : the COMBINATION {' + '.join(rollback)} - neither hurts alone, together they do")
    else:
        for t in rollback:
            only_with = [y for (x, y), c in cond.items() if x == t and sig(*c["with"]) and not sig(*c["without"])]
            always = [y for (x, y), c in cond.items() if x == t and sig(*c["with"]) and sig(*c["without"])]
            if only_with:
                kind = "conditional"
                c = cond[(t, only_with[0])]
                lines.append(f"cause      : {t} ({B.NAMES[t]}) hurts ONLY TOGETHER WITH {' and '.join(only_with)} "
                             f"({c['with'][0]:+.0f}% with it, {c['without'][0]:+.0f}% without)")
            elif len(rollback) > 1 and not single_harm[t]:
                others = [x for x in rollback if x != t]
                pg = gains["pair"].get("+".join(sorted(rollback)))
                sg = gains["single"].get(others[0]) if len(others) == 1 else None
                lines.append(f"part of fix: {t} ({B.NAMES[t]}) is not harmful alone, but rolling it back with "
                             f"{'+'.join(others)} adds "
                             + (f"{pg - sg:+.1f} pts ({pg:+.0f}% vs {sg:+.0f}%)" if pg is not None and sg is not None
                                else "more than 2 pts"))
                continue
            else:
                kind = "single" if kind == "none" else kind
                extra = ""
                if always:
                    c = cond[(t, always[0])]
                    extra = f"  ({c['with'][0]:+.0f}% with {always[0]} on, {c['without'][0]:+.0f}% with it off)"
                src = loo.get(t, {}).get("source", "measured")
                lines.append(f"cause      : {t} ({B.NAMES[t]}) hurts ON ITS OWN{extra}"
                             + ("" if src == "measured" else f"   [{src}]"))
            cause.append(t)
    for t in rollback:
        for u in enabled_by.get(t, []):
            lines.append(f"enabling   : {u} ({B.NAMES[u]}) -> {t}   (without {u}, {t} no longer applies "
                         "to this loop: provenance)")
    for h in harmful:
        if h in rollback:
            continue
        chain = [t for t in rollback if t in enables.get(h, [])]
        cnd = [t for t in rollback if (h, t) in cond and sig(*cond[(h, t)]["with"])
               and not sig(*cond[(h, t)]["without"])]
        if chain:
            lines.append(f"explained  : {h} looked harmful ({loo[h]['harm_pct']:+.0f}%) only because it enables "
                         f"{', '.join(chain)}; rolling back {', '.join(chain)} alone is enough, {h} is kept")
        elif cnd:
            lines.append(f"explained  : {h} hurts only when {', '.join(cnd)} is applied; fixed by that rollback, "
                         f"{h} is kept")
        else:
            lines.append(f"also       : {h} is harmful too but adds < 2% beyond the chosen fix (minimal change)")
    return {"kind": kind, "cause": cause, "lines": lines,
            "conditional": {f"{x}|{y}": {"with": c["with"][0], "without": c["without"][0]}
                            for (x, y), c in cond.items()}}


def attribute(bench, runs=M.RUNS, warmup=M.WARMUP, runner=None, quiet=False, use_kb=True):
    say = (lambda *x, **k: None) if quiet else print
    R = runner or M.Runner()
    IDS = B.IDS
    kb = KB(enabled=use_kb)
    say(f"Target: {kb.target['cpu']} ({kb.target['machine']}, {kb.target['vector_bits']}-bit vectors) | "
        f"knowledge base: " + (f"on, {len(kb.db['entries'])} stored results from {len(kb.db['targets'])} CPU(s)"
                               if kb.enabled else "off"))

    # ---------------- 0: build + correctness gate --------------------------------------
    say(f"Building all-on, {len(IDS)} leave-one-out variants and the reference ...")
    builds = {"all": B.build(bench)}
    for t in IDS:
        builds[t] = B.build(bench, disable=[t])
    builds["reference"] = B.build(bench, disable=IDS, name="reference")
    maps = {k: B.load_map(v) for k, v in builds.items()}
    args = builds["all"]["args"]
    gate = C.gate(builds, say=say)
    bad = {k for k, v in gate.items() if v["ok"] is False}
    for k in bad:
        kb.record(bench, "*", "correctness", k, None, None, "incorrect", note=C.describe(gate[k]))

    # ---------------- 1: monitor -------------------------------------------------------
    say("Monitor: measuring all-on and reference ...")
    d0 = R.measure({"all": builds["all"]["exe"], "reference": builds["reference"]["exe"]}, args, runs, warmup,
                   log=not quiet)
    regions = []
    for r in B.monitored_regions(maps["all"]):
        if d0["all"].get(r["region"]):
            regions.append(r)
        else:
            say(f"   note: {r['region']} is probed but never executed by this workload; skipped")
    rids = [r["region"] for r in regions]
    tA0 = {rid: M.med(d0["all"][rid]) for rid in rids}
    ref = {rid: M.med(d0["reference"][rid]) if d0["reference"].get(rid) else None for rid in rids}
    same = {rid: {t: nest_sig(maps[t], rid) == nest_sig(maps["all"], rid) for t in IDS} for rid in rids}

    # ---------------- 2: plan which single-pass variants need a test --------------------
    plan, pred = {}, {rid: {} for rid in rids}
    for t in IDS:
        need = [rid for rid in rids if not same[rid][t]]
        if t in bad:
            plan[t] = "rejected (output differs)"
            continue
        if not need:
            plan[t] = "provenance (no monitored loop changes without it)"
            continue
        dec = []
        for rid in need:
            p = kb.predict(bench, rid, "loo", t, all_on_ns=tA0[rid])
            pred[rid][t] = p
            dec.append(KB.confident(p))
        plan[t] = "knowledge" if all(dec) else "test"
    to_test = [t for t in IDS if plan[t] == "test"]
    skipped = {t: plan[t] for t in IDS if plan[t] != "test"}
    say(f"Phase 1: measuring {len(to_test)} of {len(IDS)} single-pass variants"
        + (": " + ", ".join(to_test) if to_test else "")
        + ("   (decided without a test: " + "; ".join(f"{t} by {why.split(' (')[0]}" for t, why in skipped.items())
           + ")" if skipped else ""))
    if to_test:
        d1 = R.measure({"all": builds["all"]["exe"], **{t: builds[t]["exe"] for t in to_test}}, args, runs, warmup,
                       log=not quiet)
    else:
        d1 = {"all": d0["all"]}

    report = {"benchmark": bench, "protocol": R.protocol(runs, warmup), "threshold_pct": THRESH,
              "target": kb.target, "profile": kb.profile_label, "regions": {}, "builds": {},
              "correctness": {k: {"ok": v["ok"], "inputs": v["inputs"]} for k, v in gate.items()},
              "test_plan": {"single": plan}}
    counts = {"measured_single": len(to_test), "knowledge_single": sum(1 for t in IDS if plan[t] == "knowledge"),
              "provenance_single": sum(1 for t in IDS if plan[t].startswith("provenance")),
              "measured_pairs": 0, "knowledge_pairs": 0}

    # per-region leave-one-out
    ctx, pairs_needed = {}, {}
    for reg in regions:
        rid = reg["region"]
        pooled = list(d1["all"].get(rid, []))
        for t in to_test:
            if same[rid][t]:
                pooled += d1[t].get(rid, [])
        tA = M.med(pooled)
        loo = {}
        for t in IDS:
            if same[rid][t]:
                loo[t] = {"harm_pct": 0.0, "ci95": [0.0, 0.0], "harmful": False, "source": "provenance",
                          "note": "identical code without it -> pooled (cannot affect this region)"}
            elif t in bad:
                loo[t] = {"harm_pct": None, "ci95": None, "harmful": False, "source": "rejected",
                          "note": "output differs from reference -> REJECTED, not measured"}
            elif t in to_test and d1[t].get(rid):
                s = d1[t][rid]
                h = pct(tA, M.med(s))
                lo, hi = M.boot_ci(lambda a, b: pct(a, b), [pooled, s])
                loo[t] = {"harm_pct": h, "ci95": [lo, hi], "t_without_ns": M.med(s),
                          "harmful": sig(h, [lo, hi]), "source": "measured"}
                kb.record(bench, rid, "loo", t, h, (lo, hi), verdict_of(h, [lo, hi]), n=len(s), all_on_ns=tA)
            elif pred[rid].get(t):
                p = pred[rid][t]
                loo[t] = {"harm_pct": p["mean"], "ci95": [p["lo"], p["hi"]],
                          "harmful": KB.confident(p) == "harmful", "source": p["source"]}
        cand = sorted([t for t in IDS if not same[rid][t] and loo.get(t, {}).get("harm_pct") is not None],
                      key=lambda t: -loo[t]["harm_pct"])
        suspects = cand[:TOPK]
        for p in itertools.combinations(sorted(suspects), 2):
            pairs_needed.setdefault(p, []).append(rid)
        ctx[rid] = dict(reg=reg, tA=tA, pooled=pooled, loo=loo, suspects=suspects)

    # ---------------- 3: pairs among the top-3 suspects -------------------------------------
    d2, pair_plan, pair_pred = {}, {}, {}
    if pairs_needed:
        for a, b in sorted(pairs_needed):
            lab = f"{a}+{b}"
            builds[lab] = B.build(bench, disable=[a, b])
            maps[lab] = B.load_map(builds[lab])
        pg = C.check({**{f"{a}+{b}": builds[f"{a}+{b}"] for a, b in pairs_needed}, "reference": builds["reference"]})
        for (a, b), rs in sorted(pairs_needed.items()):
            lab = f"{a}+{b}"
            if pg[lab]["ok"] is False:
                pair_plan[lab] = "rejected (output differs)"
                bad.add(lab)
                kb.record(bench, "*", "correctness", lab, None, None, "incorrect", note=C.describe(pg[lab]))
                continue
            dec = []
            for rid in rs:
                p = kb.predict(bench, rid, "pair", lab, all_on_ns=tA0[rid])
                pair_pred[(rid, lab)] = p
                dec.append(KB.confident(p))
            pair_plan[lab] = "knowledge" if all(dec) else "test"
        report["correctness"].update({k: {"ok": v["ok"], "inputs": v["inputs"]} for k, v in pg.items()
                                      if k != "reference"})
        pt = [lab for lab, p in pair_plan.items() if p == "test"]
        counts["measured_pairs"] = len(pt)
        counts["knowledge_pairs"] = sum(1 for p in pair_plan.values() if p == "knowledge")
        say(f"Phase 2: {len(pairs_needed)} pair variants among the top-3 suspects: "
            + ", ".join(f"\\{{{lab.replace('+', ',')}}}{'' if p == 'test' else ' (' + p.split(' (')[0] + ')'}"
                        for lab, p in sorted(pair_plan.items())))
        if pt:
            singles = sorted({t for lab in pt for t in lab.split("+")})
            labs = ["all"] + singles + pt
            say(f"Measuring {len(labs)} variants (all-on and singles re-measured with the pairs) ...")
            d2 = R.measure({k: builds[k]["exe"] for k in labs}, args, runs, warmup, log=not quiet)
    report["test_plan"]["pairs"] = pair_plan

    # ---------------- 4 + 5: decide and diagnose ----------------------------------------------
    for reg in regions:
        rid = reg["region"]
        c = ctx[rid]
        loo, suspects = c["loo"], c["suspects"]
        inter, pair_gain, pair_samples = [], {}, {}
        for a, b in itertools.combinations(sorted(suspects), 2):
            lab = f"{a}+{b}"
            S = [d2.get(k, {}).get(rid) for k in ("all", a, b, lab)]
            if all(S):
                I = lambda ta, ti, tj, tij: (ta - ti - tj + tij) / ta * 100.0
                val = I(*[M.med(x) for x in S])
                lo, hi = M.boot_ci(I, S)
                g = pct(M.med(S[0]), M.med(S[3]))
                glo, ghi = M.boot_ci(lambda x, y: pct(x, y), [S[0], S[3]])
                pair_gain[(a, b)] = {"gain_pct": g, "ci95": [glo, ghi], "source": "measured"}
                pair_samples[(a, b)] = S
                inter.append({"pair": [a, b], "I_pct": val, "ci95": [lo, hi],
                              "interacts": abs(val) > THRESH and (lo > 0 or hi < 0),
                              "gain_if_both_off_pct": g, "gain_ci95": [glo, ghi]})
                kb.record(bench, rid, "pair", lab, g, (glo, ghi), verdict_of(g, [glo, ghi]), n=len(S[3]),
                          all_on_ns=c["tA"], note=f"interaction {val:+.1f}%")
            elif pair_pred.get((rid, lab)) and pair_plan.get(lab) == "knowledge":
                p = pair_pred[(rid, lab)]
                pair_gain[(a, b)] = {"gain_pct": p["mean"], "ci95": [p["lo"], p["hi"]], "source": p["source"]}

        # candidate rollbacks: harmful singles, and pairs that are significantly better.
        # Compare gains measured in the SAME batch: if a single was re-measured with the pairs,
        # use that value (measurements from different batches are not comparable to 2%).
        batch_single = {}
        if d2.get("all", {}).get(rid):
            for t in IDS:
                if d2.get(t, {}).get(rid):
                    batch_single[t] = pct(M.med(d2["all"][rid]), M.med(d2[t][rid]))
        cands = [((), 0.0)]
        for t, e in loo.items():
            if e.get("harmful") and t not in bad:
                cands.append(((t,), batch_single.get(t, e["harm_pct"])))
        for p, e in pair_gain.items():
            if sig(e["gain_pct"], e["ci95"]) and f"{p[0]}+{p[1]}" not in bad:
                cands.append((p, e["gain_pct"]))
        best = max(g for _, g in cands)
        chosen = min([cs for cs in cands if cs[1] >= best - THRESH], key=lambda cs: (len(cs[0]), -cs[1]))
        rollback = list(chosen[0])
        if ref[rid] and c["tA"] > ref[rid] * (1 + THRESH / 100):
            status = "REGRESSING"
        elif rollback:
            status = "NET-POSITIVE BUT HAS A HARMFUL TRANSFORMATION"
        else:
            status = "OK"
        func = reg.get("func") or "main"
        rules = [f"T5@func:{func}" if t == "T5" else f"{t}@{rid}" for t in rollback]
        nested = reg.get("nest_transforms", [])
        enables = {}
        for t in IDS:
            if not same[rid][t] and t not in bad:
                lost = sorted((nest_of(maps["all"], rid) - nest_of(maps[t], rid)) - {t})
                if lost:
                    enables[t] = lost
        diag = diagnose(rid, loo, pair_samples, enables, rollback,
                        {"single": batch_single,
                         "pair": {f"{a}+{b}": e["gain_pct"] for (a, b), e in pair_gain.items()}})
        n_pairs = len(list(itertools.combinations(suspects, 2)))
        n_meas = 1 + sum(1 for t in IDS if loo.get(t, {}).get("source") == "measured") + len(pair_samples)
        report["regions"][rid] = {
            "func": func, "origin_func": reg.get("origin_func"),
            "nest_transforms": nested, "time_all_on_ns": c["tA"], "time_reference_ns": ref[rid],
            "leave_one_out": loo, "top3_suspects": suspects, "interactions": inter,
            "pair_gain": {f"{a}+{b}": e for (a, b), e in pair_gain.items()},
            "builds_for_region": 1 + len(IDS) + n_pairs, "measured_for_region": n_meas,
            "enables": enables, "diagnosis": diag,
            "rollback": rollback, "expected_gain_pct": chosen[1], "rules": rules, "status": status}

        # ---- print -------------------------------------------------------------
        say("=" * 74)
        say(f"REGION {rid}   (in {func}" + (f", from {reg.get('origin_func')})" if reg.get("origin_func") else ")"))
        say("=" * 74)
        say(f"Provenance (whole nest): {' '.join(nested) or 'nothing'}"
            + (f"   [never touched: {' '.join(t for t in IDS if t not in nested)}]"
               if len(nested) < len(IDS) else ""))
        if ref[rid]:
            say(f"Monitor : all-on {c['tA'] / 1e3:,.1f} us | reference (tracked passes off) {ref[rid] / 1e3:,.1f} us"
                f" | {ref[rid] / c['tA']:.2f}x speedup   (time in region per run)")
        say("harm(Ti) = t(all) - t(all\\Ti), % of t(all)   (positive = Ti slows this region)")
        for t in IDS:
            e = loo.get(t)
            if not e:
                continue
            tag = "  <- HARMFUL" if e.get("harmful") else ""
            if e["source"] in ("provenance", "rejected"):
                say(f"   {t} {B.NAMES[t]:15s} {'' if e['harm_pct'] is None else format(e['harm_pct'], '+7.1f') + '%'}"
                    f"  {e['note']}")
            elif e["source"] == "measured":
                say(f"   {t} {B.NAMES[t]:15s} {e['harm_pct']:+7.1f}%  95% CI [{e['ci95'][0]:+.1f}, "
                    f"{e['ci95'][1]:+.1f}]{tag}")
            else:
                say(f"   {t} {B.NAMES[t]:15s} {e['harm_pct']:+7.1f}%  predicted [{e['ci95'][0]:+.0f}, "
                    f"{e['ci95'][1]:+.0f}]{tag}  NOT TESTED: {e['source']}")
        say(f"Top-3 suspects: {', '.join(suspects) or 'none'}")
        if inter:
            say("I(Ti,Tj) = t(all) - t(\\Ti) - t(\\Tj) + t(\\Ti,Tj), % of t(all):")
            for x in inter:
                say(f"   {x['pair'][0]} x {x['pair'][1]}  {x['I_pct']:+6.1f}%  CI [{x['ci95'][0]:+.1f}, "
                    f"{x['ci95'][1]:+.1f}]  {'INTERACT' if x['interacts'] else 'independent'}"
                    f"   (both off: {x['gain_if_both_off_pct']:+.1f}%)")
        for (a, b), e in pair_gain.items():
            if e["source"] != "measured":
                say(f"   {a} x {b}  both off: {e['gain_pct']:+.1f}%  NOT TESTED: {e['source']}")
        if diag["lines"]:
            say("Causal diagnosis:")
            for l in diag["lines"]:
                say(f"   {l}")
        say(f"STATUS  : {status}")
        say(f"DECISION: roll back {rollback or 'nothing'}"
            + (f"   expected gain {chosen[1]:+.1f}%   rules: {'; '.join(rules)}" if rollback else
               "   (no transformation is significantly harmful)"))
        say(f"Builds used for this region: {1 + len(IDS) + n_pairs} (vs 32 for 2^5); measured {n_meas}, "
            f"the rest decided by provenance or knowledge\n")

    # ---------------- offline autotuning baseline ------------------------------
    allmeas = {}
    for d in (d1, d0, d2):
        for lab, regs in d.items():
            if lab not in bad:
                allmeas.setdefault(lab, regs)
    def total(lab):
        return sum(M.med(allmeas[lab][r]) for r in rids if allmeas[lab].get(r))
    def skip_of(lab):
        return IDS if lab == "reference" else [] if lab == "all" else lab.split("+")
    best_total = min(total(l) for l in allmeas)
    auto = min((l for l in allmeas if total(l) <= best_total * (1 + THRESH / 100)),
               key=lambda l: (len(skip_of(l)), total(l)))
    auto_skip = skip_of(auto)
    report["offline_autotune"] = {"best_global_config_disables": sorted(auto_skip), "searched": sorted(allmeas)}
    report["builds"] = {k: os.path.relpath(v["exe"], B.ROOT) for k, v in builds.items()}
    say(f"Offline autotuning baseline (best ONE global config among the {len(allmeas)} measured): "
        f"disable {sorted(auto_skip) or 'nothing'}")

    # ---------------- confidence-aware testing summary -------------------------
    per_run = sum(tA0.values())
    saved_vars = (len(IDS) - counts["measured_single"]) + counts["knowledge_pairs"]
    report["testing"] = {**counts, "variants_not_measured": saved_vars,
                         "runs_saved": saved_vars * (runs + warmup),
                         "approx_seconds_saved": saved_vars * (runs + warmup) * per_run / 1e9}
    say(f"Confidence-aware testing: measured {counts['measured_single']}/{len(IDS)} single-pass variants and "
        f"{counts['measured_pairs']}/{len(pair_plan)} pairs; decided without a test: "
        f"{counts['provenance_single']} by provenance, {counts['knowledge_single'] + counts['knowledge_pairs']} by "
        f"the knowledge base, {sum(1 for p in list(plan.values()) + list(pair_plan.values()) if p.startswith('rejected'))}"
        f" rejected by the correctness gate  ->  {saved_vars * (runs + warmup)} runs saved "
        f"(~{report['testing']['approx_seconds_saved']:.1f} s of region time)")
    kb.save()
    out = os.path.join(B.bench_dir(bench), "attribution.json")
    json.dump(report, open(out, "w"), indent=2)
    say(f"Wrote {os.path.relpath(out, B.ROOT)}" + (f"; knowledge base updated ({len(kb.db['entries'])} results)"
                                                    if kb.enabled else ""))
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bench", nargs="?", default="mix")
    ap.add_argument("--runs", type=int, default=M.RUNS)
    ap.add_argument("--warmup", type=int, default=M.WARMUP)
    ap.add_argument("--no-kb", action="store_true", help="ignore the knowledge base: test everything")
    a = ap.parse_args()
    attribute(a.bench, a.runs, a.warmup, use_kb=not a.no_kb)
