#!/usr/bin/env python3
"""TPRR - correctness gate (output equivalence)                       [feature 6]

A configuration may be used only if the program's output is identical to the
reference build (same front end, all tracked transformations off) on every test input.
A configuration that is faster but changes the output is REJECTED: it is never measured
further, never chosen as a rollback, never used as the autotuning baseline, and it is
stored in the knowledge base as a failed configuration (regression memory).

How the output is obtained (no extra builds needed):
  PolyBench : PolyBench's own array dump (its built-in argc > 42, argv[0] == "" hook);
              this is PolyBench's standard reference-output format (2 decimals).
  micro     : DIGEST lines printed by the program = exact bytes of each region's output,
              on 2 inputs (mode 0: rare branch never taken, mode 1: always taken).
              Several inputs matter: a wrong transformation can look correct on one input.

usage: python3 tprr_correctness.py <bench>      check every variant built so far
       python3 tprr_correctness.py --selftest   show that a faster-but-wrong build is rejected
"""
import argparse, glob, hashlib, json, os, subprocess, tempfile
import tprr_build as B


def _sha(text):
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def _run(exe, argv, env_extra=None, empty_argv0=False):
    env = dict(os.environ)
    for k in ("TPRR_COUNTERS", "TPRR_SAMPLE", "TPRR_DUMP"):
        env.pop(k, None)
    fd, tmp = tempfile.mkstemp(prefix="tprr_ck_", suffix=".json")
    os.close(fd)
    env["TPRR_OUT"] = tmp                     # keep the monitor's report out of the output
    env.update(env_extra or {})
    try:
        if empty_argv0:
            return subprocess.run([""] + argv, executable=exe, capture_output=True, text=True,
                                  env=env, timeout=900)
        return subprocess.run([exe] + argv, capture_output=True, text=True, env=env, timeout=900)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def outputs(info):
    """{input label: {"digest": .., "parts": {region: digest}}} for one built variant.
    Cached next to the binary (recomputed whenever the binary changes)."""
    spec = B.BENCHES[info["bench"]].get("check")
    if not spec:
        return None
    cache = os.path.join(info["dir"], "outputs.json")
    stamp = os.path.getmtime(info["exe"])
    if os.path.exists(cache):
        c = json.load(open(cache))
        if c.get("mtime") == stamp:
            return c["outputs"]
    res = {}
    if spec["kind"] == "polybench":
        r = _run(info["exe"], ["x"] * 42, empty_argv0=True)
        text = r.stderr
        i, j = text.find("==BEGIN DUMP_ARRAYS=="), text.find("==END   DUMP_ARRAYS==")
        if r.returncode:
            res["reference input"] = {"digest": f"CRASH({r.returncode})", "parts": {}}
        elif i < 0 or j < 0:
            res["reference input"] = {"digest": "NO-OUTPUT", "parts": {}}
        else:
            parts = {}
            for blk in text[i:j].split("begin dump: ")[1:]:
                name, _, body = blk.partition("\n")
                parts[name.strip()] = _sha(body)
            res["reference input"] = {"digest": _sha(text[i:j]), "parts": parts}
    else:
        for lab, argv in spec["inputs"].items():
            r = _run(info["exe"], argv, spec.get("env"))
            if r.returncode:
                res[lab] = {"digest": f"CRASH({r.returncode})", "parts": {}}
                continue
            lines = sorted(l for l in (r.stdout + r.stderr).splitlines() if l.startswith("DIGEST "))
            parts = {l.split()[1]: l.split()[2] for l in lines if len(l.split()) == 3}
            res[lab] = {"digest": _sha("\n".join(lines)) if lines else "NO-OUTPUT", "parts": parts}
    json.dump({"mtime": stamp, "outputs": res}, open(cache, "w"), indent=1)
    return res


def check(builds, ref="reference"):
    """builds = {label: build info}; builds[ref] is the reference.
    Returns {label: {"ok": True/False/None, "inputs": {..}, "differs": {input: [parts]}}}"""
    ref_out = outputs(builds[ref]) if ref in builds else None
    note = "no output check for this benchmark"
    if ref_out and any(v["digest"].startswith(("CRASH", "NO-OUTPUT")) for v in ref_out.values()):
        note = "reference build produced no output (stale build? rebuild it)"
        ref_out = None
    verdict = {}
    for lab, info in builds.items():
        if ref_out is None:
            verdict[lab] = {"ok": None, "inputs": {}, "differs": {}, "note": note}
            continue
        out = outputs(info)
        res, differs = {}, {}
        for k, rv in ref_out.items():
            ov = out.get(k, {"digest": "MISSING", "parts": {}})
            same = ov["digest"] == rv["digest"] and not rv["digest"].startswith(("CRASH", "NO-OUTPUT"))
            res[k] = "identical" if same else ("DIFFERS" if not ov["digest"].startswith("CRASH") else ov["digest"])
            if not same:
                differs[k] = sorted(p for p in set(rv["parts"]) | set(ov["parts"])
                                    if rv["parts"].get(p) != ov["parts"].get(p))
        verdict[lab] = {"ok": not differs, "inputs": res, "differs": differs}
    return verdict


def describe(v):
    if v["ok"] is None:
        return "not checked"
    if v["ok"]:
        return f"output identical on {len(v['inputs'])} input(s)"
    bad = "; ".join(f"{k}: {v['inputs'][k]}" + (f" ({', '.join(p)})" if p else "")
                    for k, p in v["differs"].items())
    return f"REJECTED - output differs from reference [{bad}]"


def gate(builds, say=print, ref="reference"):
    """Check all builds; print one line; return the verdicts."""
    v = check(builds, ref)
    checked = [k for k in v if v[k]["ok"] is not None]
    bad = [k for k in checked if not v[k]["ok"]]
    if not checked:
        say(f"Correctness gate: not checked ({next(iter(v.values()))['note'] if v else 'no builds'})")
        return v
    n_in = len(v[checked[0]]["inputs"])
    say(f"Correctness gate: {len(checked) - len(bad)}/{len(checked)} variants produce output identical to the "
        f"reference on {n_in} test input(s)" + (f"; REJECTED: {', '.join(bad)}" if bad else ""))
    for k in bad:
        say(f"   {k}: {describe(v[k])}")
    return v


# ------------------------------------------------------------------ self-test ----------
def selftest(runs=5, warmup=2, say=print):
    """Prove the gate works: an injected 'optimization' that is FASTER but WRONG must be
    rejected, even though it looks correct on the input used for timing."""
    import tprr_monitor as M
    bench, region = "mix", "mix.c:21:5:loop"
    say("Correctness self-test (feature 6)")
    say(f"   Candidate configurations for {region} (region_guard) in '{bench}':")
    builds = {
        "all passes on": B.build(bench),
        "TPRR rollback (T3 off on this loop)": B.build(bench, rollback=[f"T3@{region}"]),
        "UNSAFE 'optimization' (divisions removed)": B.build(bench, fault=region),
        "reference": B.build(bench, disable=B.IDS, name="reference"),
    }
    m = B.load_map(builds["UNSAFE 'optimization' (divisions removed)"])
    fault = m.get("injected_fault", {})
    say(f"   (the unsafe one simulates a buggy optimization: {fault.get('fdiv_removed', '?')} fdiv "
        f"instructions in the loop replaced by their numerator)")
    cands = [k for k in builds if k != "reference"]
    R = M.Runner()
    data = R.measure({k: builds[k]["exe"] for k in cands}, builds["all passes on"]["args"], runs, warmup,
                     log=False)
    t = {k: M.med(data[k][region]) for k in cands}
    v = check(builds)
    say(f"\n   {'configuration':44s} {'time in loop':>14s}   output check (2 inputs)")
    for k in sorted(cands, key=lambda k: t[k]):
        say(f"   {k:44s} {t[k] / 1e3:11,.1f} us   {describe(v[k])}")
    fastest = min(cands, key=lambda k: t[k])
    allowed = [k for k in cands if v[k]["ok"]]
    chosen = min(allowed, key=lambda k: t[k]) if allowed else None
    say(f"\n   Fastest overall : {fastest}")
    if not v[fastest]["ok"]:
        say("   -> REJECTED by the correctness gate (it even matches on input 0, the timing input; "
            "only input 1 exposes it)")
    say(f"   Chosen          : {chosen}  (fastest configuration whose output is identical)")
    ok = (not v["UNSAFE 'optimization' (divisions removed)"]["ok"]) and chosen != fastest
    say(f"   Self-test {'PASSED' if ok else 'did not show a rejection (see times above)'}")
    out = {"region": region, "times_ns": t, "verdicts": v, "fastest": fastest, "chosen": chosen,
           "injected_fault": fault, "passed": ok}
    json.dump(out, open(os.path.join(B.bench_dir(bench), "correctness_selftest.json"), "w"), indent=2)
    say(f"   Wrote {os.path.relpath(os.path.join(B.bench_dir(bench), 'correctness_selftest.json'), B.ROOT)}")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bench", nargs="?", default="mix")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
    else:
        d = B.bench_dir(a.bench)
        builds = {}
        for exe in sorted(glob.glob(os.path.join(d, "*", "prog"))):
            name = os.path.basename(os.path.dirname(exe))
            builds[name] = {"exe": exe, "dir": os.path.dirname(exe), "bench": a.bench}
        if "reference" not in builds:
            builds["reference"] = B.build(a.bench, disable=B.IDS, name="reference")
        gate(builds)
