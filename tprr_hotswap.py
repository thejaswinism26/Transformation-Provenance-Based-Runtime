#!/usr/bin/env python3
"""TPRR v2 - runtime hot-swap (prototype; slide 10 "in progress").

  done 1. Rebuild only the flagged function as a shared object, with the rollback
          rule from attribution applied by the plugin (provenance map included).
  done 2. Load it with dlopen into the RUNNING program and redirect calls through a
          trampoline pointer (runtime/tprr_swap.c), at a safe point.
  next 3. Keep monitoring; undo the swap automatically if it is not faster
          (the runtime already supports "undo <function>"; the decision loop is not wired).
  next 4. Log the decision for the next full compile.

Demo program: bench/micro/swap.c (region_guard called through TPRR_CALL).
usage: python3 tprr_hotswap.py [--phases 20] [--reps 2000] [--swap-after 6]
"""
import argparse, json, os, signal, subprocess, sys, tempfile, time
import tprr_build as B
import tprr_monitor as M

BENCH = "swap"


def build_so(bench, rules, func):
    """Steps 1: compile only the region's function (-DTPRR_SO_ONLY) into a .so."""
    b = B.BENCHES[bench]
    d = os.path.join(B.bench_dir(bench), "hotswap")
    os.makedirs(d, exist_ok=True)
    bc = os.path.join(d, "so_src.bc")
    B.sh([B.CLANG] + B.CFLAGS + ["-g", "-fPIC", "-DTPRR_SO_ONLY", "-Xclang", "-disable-llvm-optzns",
         "-emit-llvm", "-c", "-I", os.path.join(B.ROOT, "runtime"), b["src"], "-o", bc])
    env = dict(os.environ, TPRR_MAP_OUT=os.path.join(d, "map.plugin.json"),
               TPRR_ROLLBACK=";".join(rules), TPRR_PROBES="0", TPRR_DISABLE="")
    ll, remarks = os.path.join(d, "so.ll"), os.path.join(d, "remarks.yaml")
    B.sh([B.OPT, f"-load-pass-plugin={B.PLUGIN}", "-passes=default<O3>"] + B.OPT_FLAGS +
         [bc, "-S", "-o", ll, f"-pass-remarks-output={remarks}",
          "-pass-remarks-filter=loop-unroll|loop-vectorize"], env=env)
    obj, so = os.path.join(d, "so.o"), os.path.join(d, f"{func}.so")
    B.sh([B.LLC, "-O3", "-relocation-model=pic", "-filetype=obj", ll, "-o", obj])
    B.sh([B.CLANG, "-shared", obj, "-o", so])
    m = B.finalize_map(os.path.join(d, "map.plugin.json"), remarks, so, "hotswap-so", bench)
    json.dump(m, open(os.path.join(d, "tprr_map.json"), "w"), indent=2)
    return so, m


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--phases", type=int, default=20)
    ap.add_argument("--reps", type=int, default=2000)
    ap.add_argument("--swap-after", type=int, default=6, help="request the swap after this many phases")
    a = ap.parse_args()

    att_p = os.path.join(B.bench_dir(BENCH), "attribution.json")
    if not os.path.exists(att_p):
        print("No attribution for the swap demo yet; running it (5 runs) ...")
        import tprr_attribution
        tprr_attribution.attribute(BENCH, runs=5, warmup=2, quiet=True)
    att = json.load(open(att_p))
    flagged = {r: e for r, e in att["regions"].items() if e["rollback"]}
    if not flagged:
        sys.exit("Attribution found nothing harmful in the swap demo; nothing to hot-swap.")
    rid, e = next(iter(flagged.items()))
    func = e["origin_func"]
    print(f"Flagged region {rid} in {func}(): roll back {e['rollback']} "
          f"(attribution expected {e['expected_gain_pct']:+.0f}%)")

    print("Step 1: rebuilding only that function as a shared object ...")
    so, m = build_so(BENCH, e["rules"], func)
    reg = next((r for r in m["regions"] if r["region"] == rid), {})
    print(f"   {os.path.relpath(so, B.ROOT)}   provenance of {rid} in the .so: "
          f"{' '.join(t['id'] for t in reg.get('transforms', [])) or '-'}"
          f"   (rolled back: {', '.join(e['rollback'])})")

    prog = B.build(BENCH)
    req = tempfile.NamedTemporaryFile("w", delete=False, suffix=".swapreq")
    req.close()
    R = M.Runner()
    cmd = ([R.taskset, "-c", str(R.core)] if R.taskset else []) + [prog["exe"], str(a.phases), str(a.reps), "0"]
    print(f"Step 2: running the program; swap requested after phase {a.swap_after} (SIGUSR1 + dlopen) ...")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                         env=dict(os.environ, TPRR_SWAP_REQ=req.name))
    phases, requested_at = [], None
    for line in p.stdout:
        f = line.split()
        if not f or f[0] != "PHASE":
            continue
        idx, ns, src = int(f[1]), float(f[2]), f[3]
        phases.append({"phase": idx, "ns_per_call": ns, "running": "rolled-back .so" if src != "original" else "original"})
        if idx + 1 == a.swap_after and requested_at is None:
            open(req.name, "w").write(f"{func} {so}\n")
            p.send_signal(signal.SIGUSR1)
            requested_at = idx
    err = p.stderr.read()
    p.wait()
    os.unlink(req.name)
    if p.returncode:
        sys.exit(f"program failed:\n{err}")

    print(f"\n{'phase':>5s} {'ns/call':>10s}  code running")
    for x in phases:
        mark = "   <- swap requested" if x["phase"] == requested_at else ""
        print(f"{x['phase']:5d} {x['ns_per_call']:10.0f}  {x['running']}{mark}")
    before = [x["ns_per_call"] for x in phases if x["running"] == "original"]
    after = [x["ns_per_call"] for x in phases if x["running"] != "original"]
    swap_log = [l for l in err.splitlines() if l.startswith("[tprr-swap]")]
    res = {"region": rid, "function": func, "rolled_back": e["rollback"], "so": os.path.relpath(so, B.ROOT),
           "swap_log": swap_log, "phases": phases}
    if before and after:
        sp = M.med(before) / M.med(after)
        res.update(median_before_ns=M.med(before), median_after_ns=M.med(after), speedup=sp)
        print(f"\nMedian before swap {M.med(before):,.0f} ns/call, after {M.med(after):,.0f} ns/call "
              f"-> {sp:.2f}x, without restarting the program")
    print("\n".join("   " + l for l in swap_log))
    print("Not yet automated: undo-if-slower decision loop and decision log (Review 3).")
    out = os.path.join(B.bench_dir(BENCH), "hotswap_report.json")
    json.dump(res, open(out, "w"), indent=2)
    print(f"Wrote {os.path.relpath(out, B.ROOT)}")


if __name__ == "__main__":
    main()
