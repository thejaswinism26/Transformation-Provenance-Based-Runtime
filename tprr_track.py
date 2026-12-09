#!/usr/bin/env python3
"""TPRR prototype, step 1: run passes one at a time and record which
function (region) each transformation changed -> provenance map."""
import re, subprocess, json, hashlib, sys, os

OPT = "opt-18"

# Untracked preparation: puts the IR in the shape the real passes expect.
PREP = "function(sroa,instcombine,simplifycfg,loop-simplify,lcssa,loop-mssa(loop-rotate))"

# Tracked transformations: (id, name, pass pipeline, extra opt flags)
PIPELINE = [
    ("T1", "inline",         "inline",                         []),
    ("T2", "licm",           "function(loop-mssa(licm))",      []),
    ("T3", "loop-vectorize", "function(loop-vectorize)",       ["-force-vector-width=4", "-force-vector-interleave=1"]),
    ("T4", "loop-unroll",    "function(loop-unroll)",          ["-unroll-count=8", "-unroll-allow-partial", "-unroll-runtime"]),
]

def run_opt(inp, out, passes, extra):
    cmd = [OPT, f"-passes={passes}", "-S", inp, "-o", out] + extra
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        sys.exit("opt failed:\n" + " ".join(cmd) + "\n" + r.stderr)

def split_functions(ir):
    funcs = {}
    for m in re.finditer(r'^define[^\n]*?@([\w.$-]+)\([^\n]*\{\n.*?^\}', ir, re.M | re.S):
        funcs[m.group(1)] = m.group(0)
    return funcs

def n_instr(body):
    return sum(1 for l in body.splitlines()
               if l.startswith("  ") and not l.strip().startswith(";"))

def sig(body):
    return hashlib.sha1(re.sub(r";[^\n]*", "", body).encode()).hexdigest()

def run_pipeline(src, outdir, skip=()):
    os.makedirs(outdir, exist_ok=True)
    cur = f"{outdir}/00_prep.ll"
    run_opt(src, cur, PREP, [])
    prov, order = {}, 0
    for tid, name, passes, extra in PIPELINE:
        if tid in skip:
            continue
        order += 1
        nxt = f"{outdir}/{order:02d}_{tid}_{name}.ll"
        before = split_functions(open(cur).read())
        run_opt(cur, nxt, passes, extra)
        after = split_functions(open(nxt).read())
        for fn, body in after.items():
            if fn not in before or sig(body) != sig(before[fn]):
                prov.setdefault(fn, []).append({
                    "id": tid, "pass": name, "params": extra, "order": order,
                    "instr_before": n_instr(before[fn]) if fn in before else None,
                    "instr_after": n_instr(body)})
        for fn in before:
            if fn not in after:
                prov.setdefault(fn, []).append(
                    {"id": tid, "pass": name, "order": order, "event": "function removed"})
        cur = nxt
    return cur, prov

def stamp(ll_in, prov, ll_out):
    """Write provenance into the IR itself as function-level metadata."""
    ir = open(ll_in).read()
    ids = [int(x) for x in re.findall(r"^!(\d+) =", ir, re.M)]
    nxt = [max(ids) + 1 if ids else 0]
    meta = []
    def repl(m):
        fn = m.group(2)
        entries = [p for p in prov.get(fn, []) if "event" not in p]
        if not entries:
            return m.group(0)
        s = ", ".join(f'!"{p["id"]}:{p["pass"]}"' for p in entries)
        meta.append(f"!{nxt[0]} = !{{{s}}}")
        line = m.group(0)[:-1].rstrip() + f" !tprr.prov !{nxt[0]} {{"
        nxt[0] += 1
        return line
    ir = re.sub(r"^(define[^\n]*?@([\w.$-]+)\([^\n]*\{)$", repl, ir, flags=re.M)
    open(ll_out, "w").write(ir.rstrip() + "\n" + "\n".join(meta) + "\n")

if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else "kernel.ll"
    final, prov = run_pipeline(src, "out/full")
    json.dump(prov, open("out/provenance.json", "w"), indent=2)
    stamp(final, prov, "out/stamped.ll")
    print("\nRegion -> transformations that changed it")
    for fn, recs in prov.items():
        chain = " -> ".join(f'{r["id"]}({r["pass"]})' + ("[removed]" if "event" in r else "") for r in recs)
        print(f"  {fn:8s} {chain}")
    print("\nWrote out/provenance.json and out/stamped.ll")