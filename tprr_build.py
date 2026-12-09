#!/usr/bin/env python3
"""TPRR v2 - build a benchmark through the provenance compiler and write its map.

One build = one variant of one benchmark:
  1. clang-18 front end (-g, no LLVM passes)          -> src.bc   (cached)
  2. opt-18 -load-pass-plugin=build/libTPRR.so -passes='default<O3>'
       TPRR_DISABLE  = transformations switched off everywhere (attribution variants)
       TPRR_ROLLBACK = per-region rollback rules (selective rollback)
       TPRR_PROBES=1 = runtime probes around monitored regions
  3. llc-18 + link with the runtime monitor (runtime/tprr_rt.c)
  4. provenance map: plugin map + address ranges (symbols + DWARF line table)
     + unroll factor / vector width from optimization remarks
     -> out2/<bench>/<variant>/tprr_map.json, also embedded as section .tprr

usage: python3 tprr_build.py <bench> [--disable T3,T4] [--rollback "T4@gemm.c:93:8:loop"] [--name NAME]
       python3 tprr_build.py --list
"""
import argparse, json, os, platform, re, shutil, subprocess, sys

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, os.environ.get("TPRR_OUT_DIR", "out2"))
PLUGIN = os.path.join(ROOT, "build", "libTPRR.so")
PB = os.path.join(ROOT, "bench", "polybench")
CLANG, OPT, LLC = "clang-18", "opt-18", "llc-18"
NM, DWARFDUMP, OBJCOPY = "llvm-nm-18", "llvm-dwarfdump-18", "llvm-objcopy-18"
# -march=native on x86; -mcpu=native on ARM (e.g. the dev container on Apple Silicon)
_NATIVE = "-mcpu=native" if platform.machine() in ("aarch64", "arm64") else "-march=native"
CFLAGS = os.environ.get("TPRR_CFLAGS", f"-O3 {_NATIVE}").split()
DATASET = os.environ.get("TPRR_DATASET", "MEDIUM")
# Extra opt flags = pipeline profile. Empty = plain -O3. The Review 1 profile forces
# unroll x8 and vector width 4:  TPRR_OPT_FLAGS="-unroll-count=8 -unroll-runtime
# -unroll-allow-partial -force-vector-width=4"  (use a separate TPRR_OUT_DIR for it)
OPT_FLAGS = os.environ.get("TPRR_OPT_FLAGS", "").split()

TRANSFORMS = [("T1", "inline"), ("T2", "licm"), ("T3", "loop-vectorize"),
              ("T4", "loop-unroll"), ("T5", "slp-vectorize")]
IDS = [t for t, _ in TRANSFORMS]
NAMES = dict(TRANSFORMS)

# "check" = how the correctness gate gets a program's output (see tprr_correctness.py):
#   polybench : PolyBench's own array dump (its argc>42 / argv[0]=="" hook, no rebuild needed)
#   digest    : DIGEST lines printed by the program, on each listed test input
def _pb(rel):
    return dict(src=os.path.join(PB, rel), poly=True, args=[], filter="kernel_",
                check={"kind": "polybench"})

BENCHES = {
    "gemm":      _pb("linear-algebra/blas/gemm/gemm.c"),
    "2mm":       _pb("linear-algebra/kernels/2mm/2mm.c"),
    "syr2k":     _pb("linear-algebra/blas/syr2k/syr2k.c"),
    "atax":      _pb("linear-algebra/kernels/atax/atax.c"),
    "jacobi-2d": _pb("stencils/jacobi-2d/jacobi-2d.c"),
    "seidel-2d": _pb("stencils/seidel-2d/seidel-2d.c"),
    "mix":       dict(src=os.path.join(ROOT, "bench", "micro", "mix.c"), poly=False,
                      args=["5000", os.environ.get("TPRR_MODE", "0")], filter="region_",
                      check={"kind": "digest", "inputs": {"input 0": ["3", "0"], "input 1": ["3", "1"]}}),
    # Review 1 regions/*.c + driver.c as one program
    "regions":   dict(src=os.path.join(ROOT, "bench", "micro", "regions_v1.c"), poly=False,
                      args=["4096", "5000", os.environ.get("TPRR_MODE", "0")],
                      filter="kernel,stencil,guarded",
                      check={"kind": "digest", "env": {"TPRR_DUMP": "1"},
                             "inputs": {"input 0": ["4096", "2", "0"], "input 1": ["4096", "2", "1"]}}),
    # hot-swap prototype: region called through a trampoline pointer
    "swap":      dict(src=os.path.join(ROOT, "bench", "micro", "swap.c"), poly=False,
                      args=["20", "400", os.environ.get("TPRR_MODE", "0")], filter="region_",
                      swap=True, ldflags=["-ldl", "-rdynamic"]),
}
POLYBENCH_SET = ["gemm", "2mm", "syr2k", "atax", "jacobi-2d", "seidel-2d"]
MICRO_SET = ["mix", "regions"]


def sh(cmd, env=None, quiet=True):
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if r.returncode:
        sys.exit("command failed:\n  " + " ".join(cmd) + "\n" + r.stderr[-4000:])
    return r


def tag_of(disable=(), rollback=(), fault=None):
    if fault:
        return "unsafe_fault"
    if rollback:
        return "selective"
    return "off_" + ("-".join(sorted(disable)) if disable else "nothing")


def bench_dir(bench):
    d = os.path.join(OUT, bench)
    os.makedirs(d, exist_ok=True)
    return d


def _newer(target, *sources):
    return os.path.exists(target) and all(os.path.getmtime(target) >= os.path.getmtime(s)
                                          for s in sources if os.path.exists(s))


def frontend(bench):
    """clang front end only: IR with debug info and loop locations, no LLVM passes."""
    b = BENCHES[bench]
    out = os.path.join(bench_dir(bench), "src.bc")
    if _newer(out, b["src"], __file__):
        return out
    inc = ["-I", os.path.join(ROOT, "runtime")]
    if b["poly"]:
        inc += ["-I", os.path.join(PB, "utilities"), "-I", os.path.dirname(b["src"]),
                f"-D{DATASET}_DATASET"]
    sh([CLANG] + CFLAGS + ["-g", "-Xclang", "-disable-llvm-optzns", "-emit-llvm", "-c"]
       + inc + [b["src"], "-o", out])
    return out


def support_objects(bench):
    """Runtime monitor (+ PolyBench utilities), compiled once, without the plugin."""
    objs = []
    rt_src = os.path.join(ROOT, "runtime", "tprr_rt.c")
    rt = os.path.join(OUT, "tprr_rt.o")
    os.makedirs(OUT, exist_ok=True)
    if not _newer(rt, rt_src):
        sh([CLANG, "-O2", "-fPIC", "-c", rt_src, "-o", rt])
    objs.append(rt)
    if BENCHES[bench].get("swap"):
        sw_src = os.path.join(ROOT, "runtime", "tprr_swap.c")
        sw = os.path.join(OUT, "tprr_swap.o")
        if not _newer(sw, sw_src, os.path.join(ROOT, "runtime", "tprr_swap.h")):
            sh([CLANG, "-O2", "-fPIC", "-c", sw_src, "-o", sw])
        objs.append(sw)
    if BENCHES[bench]["poly"]:
        pu = os.path.join(OUT, "polybench.o")
        src = os.path.join(PB, "utilities", "polybench.c")
        if not _newer(pu, src):
            sh([CLANG, "-O2", "-I", os.path.join(PB, "utilities"), "-c", src, "-o", pu])
        objs.append(pu)
    return objs


# ---------------------------------------------------------------- remarks ------
_REMARK = re.compile(r"^--- !(\w+)\n(.*?)^\.\.\.$", re.M | re.S)

def parse_remarks(path):
    """Unroll factor / vector width per loop region, from opt's YAML remarks."""
    params = {}
    if not os.path.exists(path):
        return params
    text = open(path).read()
    for kind, body in _REMARK.findall(text):
        if kind != "Passed":
            continue
        p = re.search(r"^Pass:\s+(\S+)", body, re.M)
        loc = re.search(r"DebugLoc:\s+\{\s*File:\s*'?([^,']+)'?,\s*Line:\s*(\d+),\s*Column:\s*(\d+)\s*\}", body)
        if not p or not loc:
            continue
        region = f"{os.path.basename(loc.group(1))}:{loc.group(2)}:{loc.group(3)}:loop"
        args = dict(re.findall(r"^\s+- (\w+):\s+'?([^'\n]*)'?$", body, re.M))
        name = re.search(r"^Name:\s+(\S+)", body, re.M).group(1)
        e = params.setdefault(region, {})
        if p.group(1) == "loop-vectorize" and "VectorizationFactor" in args:
            e["T3"] = {"vf": int(args["VectorizationFactor"]),
                       "interleave": int(args.get("InterleaveCount", 1))}
        elif p.group(1) == "loop-unroll":
            if name == "FullyUnrolled":
                e["T4"] = {"factor": "full", "trip_count": int(args.get("UnrollCount", 0) or 0)}
            elif "UnrollCount" in args:
                e["T4"] = {"factor": int(args["UnrollCount"])}
    return params


# ---------------------------------------------------------------- addresses ----
def symbol_ranges(exe):
    out = {}
    for line in sh([NM, "-S", "--defined-only", exe]).stdout.splitlines():
        f = line.split()
        if len(f) == 4 and f[2] in "tTwW":
            out[f[3]] = (int(f[0], 16), int(f[0], 16) + int(f[1], 16))
    return out


def line_intervals(exe):
    """[(start, end, file_basename, line)] from the DWARF line table."""
    text = sh([DWARFDUMP, "--debug-line", exe]).stdout
    res = []
    for table in text.split("debug_line[")[1:]:
        files = {}
        for m in re.finditer(r"file_names\[\s*(\d+)\]:\s*\n\s*name:\s*\"([^\"]+)\"", table):
            files[int(m.group(1))] = os.path.basename(m.group(2))
        rows = re.findall(r"^0x([0-9a-f]+)\s+(\d+)\s+(\d+)\s+(\d+)\s+\d+\s+\d+(?:\s+\d+)?\s*(.*)$",
                          table, re.M)
        for k, (a, ln, _col, fi, flags) in enumerate(rows):
            if "end_sequence" in flags or k + 1 >= len(rows):
                continue
            start, end = int(a, 16), int(rows[k + 1][0], 16)
            if int(ln) and end > start:
                res.append((start, end, files.get(int(fi), "?"), int(ln)))
    return res


def merge(iv):
    iv = sorted(iv)
    out = []
    for s, e in iv:
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def finalize_map(plugin_map, remarks, exe, variant, bench):
    pm = json.load(open(plugin_map))
    rem = parse_remarks(remarks)
    # Remarks on loop copies that lost their source location (e.g. runtime-unroll
    # remainders) are keyed by a body location: attach them to the innermost region
    # whose source range contains it, as the plugin does for the copies themselves.
    loops = [(rid, e) for rid, e in pm["regions"].items() if e["kind"] == "loop" and "line" in e]
    for key in [k for k in rem if k not in pm["regions"]]:
        f, ln, col, _ = key.rsplit(":", 3)
        hits = [(e["end_line"] - e["line"], rid) for rid, e in loops
                if e["file"] == f and e["line"] <= int(ln) <= e["end_line"]]
        if hits:
            tgt = rem.setdefault(min(hits)[1], {})
            for t, params in rem.pop(key).items():
                tgt.setdefault(t, params)
    syms = symbol_ranges(exe)
    lines = line_intervals(exe)
    regions = []
    for rid, e in pm["regions"].items():
        r = {"region": rid, "kind": e["kind"], "present": e["present"]}
        for k in ("funcs", "origin_func", "file", "line", "end_line", "depth", "parent",
                  "probed", "final_hash", "instr_final", "loop_copies"):
            if k in e:
                r[k] = e[k]
        r["func"] = (e.get("funcs") or [None])[0]
        tr = []
        for t in e["transforms"]:
            x = {"id": t["id"], "pass": t["pass"], "order": t["order"]}
            x.update(rem.get(rid, {}).get(t["id"], {}))
            if "vf" in t and "vf" not in x and t["id"] in ("T3", "T5"):
                x["vf"] = t["vf"]
            if t["times"] > 1:
                x["times"] = t["times"]
            tr.append(x)
        r["transforms"] = tr
        if e["events"]:
            r["events"] = e["events"]
        # address ranges
        iv = []
        if e["kind"] == "function":
            name = rid[1:]
            if name in syms:
                iv = [list(syms[name])]
        elif e["present"] and "file" in e:
            lo, hi = e["line"], e.get("end_line", e["line"])
            iv = merge([(s, en) for s, en, f, ln in lines if f == e["file"] and lo <= ln <= hi])
        if iv:
            r["addr"] = [hex(iv[0][0]), hex(iv[-1][1])]
            r["ranges"] = [[hex(s), hex(en)] for s, en in iv[:64]]
            r["code_bytes"] = sum(en - s for s, en in iv)
        regions.append(r)
    # transformations anywhere in the loop nest (what a rollback of the nest affects)
    by = {r["region"]: r for r in regions}
    for r in regions:
        ids = {t["id"] for t in r["transforms"]}
        for o in regions:
            p, seen = o.get("parent"), 0
            while p and p in by and seen < 32:
                if p == r["region"]:
                    ids |= {t["id"] for t in o["transforms"]}
                    break
                p, seen = by[p].get("parent"), seen + 1
        r["nest_transforms"] = sorted(ids)
    regions.sort(key=lambda r: (r["kind"] != "function", r.get("file", ""), r.get("line", 0),
                                r["region"]))
    out = {"benchmark": bench, "variant": variant, "binary": os.path.relpath(exe, ROOT),
           "module": pm["module"], "transforms": pm["transforms"],
           "disabled": pm["disabled"], "rollback_rules": pm["rollback_rules"],
           "regions": regions}
    if "injected_fault" in pm:
        out["injected_fault"] = pm["injected_fault"]
    return out


def source_files(bench):
    """Every project source file a benchmark is built from (for the knowledge base key)."""
    b = BENCHES[bench]
    files = [b["src"]]
    if b["poly"]:
        d = os.path.dirname(b["src"])
        files += sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(".h"))
    if bench == "regions":
        files += [os.path.join(ROOT, "regions", f) for f in ("kernel.c", "stencil.c", "guarded.c")]
        files += [os.path.join(ROOT, "driver.c")]
    return files


def build(bench, disable=(), rollback=(), name=None, probes=True, fault=None):
    """Build one variant. Returns {"exe", "map", "dir", "args"}.
    fault = region id: correctness self-test only (simulated buggy optimization)."""
    if not os.path.exists(PLUGIN):
        sys.exit(f"plugin not built: {PLUGIN}\n  run: cmake -S plugin -B build && cmake --build build")
    b = BENCHES[bench]
    name = name or tag_of(disable, rollback, fault)
    d = os.path.join(bench_dir(bench), name)
    os.makedirs(d, exist_ok=True)
    bc = frontend(bench)
    env = dict(os.environ)
    env.update(TPRR_MAP_OUT=os.path.join(d, "map.plugin.json"),
               TPRR_DISABLE=",".join(sorted(disable)),
               TPRR_ROLLBACK=";".join(rollback),
               TPRR_PROBES="1" if probes else "0",
               TPRR_INJECT_FAULT=fault or "",
               TPRR_PROBE_FILTER=b["filter"])
    ll = os.path.join(d, "opt.ll")
    remarks = os.path.join(d, "remarks.yaml")
    sh([OPT, f"-load-pass-plugin={PLUGIN}", "-passes=default<O3>"] + OPT_FLAGS + [bc, "-S", "-o", ll,
        f"-pass-remarks-output={remarks}", "-pass-remarks-filter=loop-unroll|loop-vectorize"],
       env=env)
    json.dump({"cflags": CFLAGS, "opt_flags": OPT_FLAGS, "dataset": DATASET},
              open(os.path.join(d, "build_flags.json"), "w"))
    obj = os.path.join(d, "prog.o")
    sh([LLC, "-O3", "-relocation-model=pic", "-filetype=obj", ll, "-o", obj])
    exe = os.path.join(d, "prog")
    sh([CLANG, obj] + support_objects(bench) + ["-lm"] + b.get("ldflags", []) + ["-o", exe])
    m = finalize_map(os.path.join(d, "map.plugin.json"), remarks, exe, name, bench)
    mp = os.path.join(d, "tprr_map.json")
    json.dump(m, open(mp, "w"), indent=2)
    sh([OBJCOPY, "--add-section", f".tprr={mp}", "--set-section-flags", ".tprr=noload,readonly",
        exe])
    return {"exe": exe, "map": mp, "dir": d, "args": b["args"], "name": name, "bench": bench}


def load_map(path_or_info):
    p = path_or_info["map"] if isinstance(path_or_info, dict) else path_or_info
    return json.load(open(p))


def monitored_regions(m):
    """Probed loop regions = the units we time, attribute and roll back."""
    return [r for r in m["regions"] if r.get("probed")]


def nest_members(m, region):
    """All regions inside a probed region's loop nest (itself included)."""
    by = {r["region"]: r for r in m["regions"]}
    out = []
    for r in m["regions"]:
        p, seen = r["region"], 0
        while p and p in by and seen < 32:
            if p == region:
                out.append(r)
                break
            p, seen = by[p].get("parent"), seen + 1
    return out


def print_map(m, only_kernel=True):
    print(f"Provenance map for {m['benchmark']} [{m['variant']}]  ({m['binary']}, also in section .tprr)")
    for r in m["regions"]:
        if only_kernel and r["kind"] == "loop" and r.get("origin_func", "").startswith(("init_", "print_")):
            continue
        if r["kind"] == "function" and not r["transforms"]:
            continue
        chain = " -> ".join(
            t["id"] + "(" + t["pass"] + "".join(f",{k}={t[k]}" for k in ("vf", "interleave", "factor")
                                                 if k in t) + ")" for t in r["transforms"]) or "-"
        where = f"in {r.get('func')}" + (f" from {r['origin_func']}" if r.get("origin_func")
                                         and r.get("origin_func") != r.get("func") else "")
        addr = f" {r['addr'][0]}-{r['addr'][1]}" if "addr" in r else ""
        flag = " [probed]" if r.get("probed") else ""
        gone = "" if r["present"] else " [no longer exists]"
        print(f"  {r['region']:24s} {where:28s}{addr:22s}{flag}{gone}\n      {chain}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bench", nargs="?", default="gemm")
    ap.add_argument("--disable", default="", help="comma list, e.g. T3,T4")
    ap.add_argument("--rollback", default="", help="rules separated by ';', e.g. T4@gemm.c:93:8:loop")
    ap.add_argument("--name")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        print("benchmarks:", ", ".join(BENCHES))
        sys.exit(0)
    info = build(a.bench, [x for x in a.disable.split(",") if x],
                 [x for x in a.rollback.split(";") if x], a.name)
    print_map(load_map(info))
    print(f"\nbinary: {os.path.relpath(info['exe'], ROOT)}\nmap   : {os.path.relpath(info['map'], ROOT)}")
