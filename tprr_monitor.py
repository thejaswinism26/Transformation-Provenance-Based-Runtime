#!/usr/bin/env python3
"""TPRR v2 - runtime monitor.

Timing protocol (Review 1 cited Mytkowicz et al.: measurement bias can flip conclusions)
  * pinned to one core (taskset)
  * CPU frequency scaling checked; fixed with --fix-freq when we are root
  * 3 warm-up rounds discarded, then 10 measured rounds, median reported
  * environment size varied on every run (random padding variable, 0-4 KB)
  * variants interleaved round-robin in a shuffled order, so drift hits all equally
Per-region time comes from the entry/exit probes inserted by the plugin (TSC).

Extra, separate runs (so their overhead never pollutes timing runs)
  * counters : perf_event_open per region (cycles, instructions, branch / L1-I misses)
  * sampling : SIGPROF sampler; samples mapped to regions through the provenance map

usage: python3 tprr_monitor.py <bench> [--runs 10] [--warmup 3] [--fix-freq]
  Builds the all-on binary and the reference binary (tracked transformations off),
  measures both, and queues regions that run slower than the reference.
"""
import argparse, json, os, random, shutil, statistics, subprocess, sys, tempfile
import tprr_build as B

WARMUP, RUNS, NOISE_FLOOR = 3, 10, 0.02


def pick_core():
    cores = sorted(os.sched_getaffinity(0))
    return cores[-1]          # usually the least busy one


def freq_status(core, fix=False):
    base = f"/sys/devices/system/cpu/cpu{core}/cpufreq"
    gov = os.path.join(base, "scaling_governor")
    if not os.path.exists(gov):
        return "not exposed by this machine (VM/WSL): cannot fix, relying on medians"
    cur = open(gov).read().strip()
    if cur != "performance" and fix:
        try:
            open(gov, "w").write("performance")
            cur = open(gov).read().strip()
        except OSError:
            pass
    return f"governor={cur}" + ("" if cur == "performance" else
                                "  (run with sudo --fix-freq, or: sudo cpupower frequency-set -g performance)")


class Runner:
    def __init__(self, core=None, seed=1, fix_freq=False):
        self.core = pick_core() if core is None else core
        self.rnd = random.Random(seed)
        self.taskset = shutil.which("taskset")
        self.freq = freq_status(self.core, fix_freq)
        self.tmp = tempfile.mkdtemp(prefix="tprr_")

    def protocol(self, runs=RUNS, warmup=WARMUP):
        return {"pinned_core": self.core, "pin_tool": "taskset" if self.taskset else "sched_setaffinity",
                "cpu_frequency": self.freq, "warmup_rounds_discarded": warmup,
                "measured_rounds": runs, "statistic": "median",
                "env_size_variation": "random TPRR_PAD of 0-4095 bytes per run",
                "order": "shuffled round-robin over variants"}

    def run(self, exe, args, extra_env=None):
        env = dict(os.environ)
        env.pop("TPRR_COUNTERS", None)
        env.pop("TPRR_SAMPLE", None)
        env["TPRR_PAD"] = "x" * self.rnd.randrange(0, 4096)
        out = os.path.join(self.tmp, "rt.json")
        env["TPRR_OUT"] = out
        if extra_env:
            env.update(extra_env)
        cmd = [exe] + list(args)
        pre = None
        if self.taskset:
            cmd = [self.taskset, "-c", str(self.core)] + cmd
        else:
            pre = lambda: os.sched_setaffinity(0, {self.core})
        r = subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           text=True, preexec_fn=pre)
        if r.returncode:
            sys.exit(f"run failed: {' '.join(cmd)}\n{r.stderr}")
        return json.load(open(out))

    def measure(self, variants, args, runs=RUNS, warmup=WARMUP, metric="ns", log=True):
        """variants = {label: exe}. Returns {label: {region: [samples]}}.
        Metric = total ns spent in the region per run. (Not ns per probe entry: LLVM can
        split one loop into several copies, e.g. vector body + scalar remainder, and the
        number of copies differs between variants.)"""
        data = {lab: {} for lab in variants}
        labels = list(variants)
        total = warmup + runs
        for rnd in range(total):
            self.rnd.shuffle(labels)
            for lab in labels:
                res = self.run(variants[lab], args)
                if rnd < warmup:
                    continue
                for reg, v in res["regions"].items():
                    data[lab].setdefault(reg, []).append(v[metric])
            if log and sys.stdout.isatty():
                print(f"\r   round {rnd + 1}/{total}" + (" (warm-up)" if rnd < warmup else "") + " " * 8,
                      end="", flush=True)
        if log:
            print(("\r" if sys.stdout.isatty() else "") +
                  f"   {len(variants)} variants x ({warmup} warm-up + {runs} measured) runs done" + " " * 8)
        return data

    def counters(self, exe, args, runs=3):
        acc, status = {}, ""
        for _ in range(runs):
            res = self.run(exe, args, {"TPRR_COUNTERS": "1"})
            status = res.get("counters_status", "")
            for reg, v in res["regions"].items():
                for ev, n in v.get("counters", {}).items():
                    acc.setdefault(reg, {}).setdefault(ev, []).append(n)
        return status, {r: {e: statistics.median(v) for e, v in evs.items()} for r, evs in acc.items()}

    def sample(self, exe, args, m, hz=4999, runs=3):
        """Statistical sampling: share of samples per region (innermost region wins)."""
        spans = []
        for r in m["regions"]:
            for s, e in r.get("ranges", []):
                spans.append((int(s, 16), int(e, 16), r.get("code_bytes", 1), r["region"]))
        counts, total = {}, 0
        for _ in range(runs):
            res = self.run(exe, args, {"TPRR_SAMPLE": str(hz)})
            for pc, n in res.get("sampling", {}).get("pc_hist", []):
                total += n
                hits = [x for x in spans if x[0] <= pc < x[1]]
                reg = min(hits, key=lambda x: x[2])[3] if hits else "(outside tagged regions)"
                counts[reg] = counts.get(reg, 0) + n
        return total, {k: v / total for k, v in sorted(counts.items(), key=lambda kv: -kv[1])} if total else {}


def med(x):
    return statistics.median(x)


def boot_ci(fn, samples, iters=2000, seed=7):
    """95% bootstrap CI of fn(*medians) where samples is a list of sample lists."""
    rnd = random.Random(seed)
    vals = []
    for _ in range(iters):
        vals.append(fn(*[med(rnd.choices(s, k=len(s))) for s in samples]))
    vals.sort()
    return vals[int(0.025 * iters)], vals[int(0.975 * iters)]


def cv(x):
    return statistics.pstdev(x) / statistics.mean(x) if len(x) > 1 and statistics.mean(x) else 0.0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bench", nargs="?", default="gemm")
    ap.add_argument("--runs", type=int, default=RUNS)
    ap.add_argument("--warmup", type=int, default=WARMUP)
    ap.add_argument("--fix-freq", action="store_true")
    a = ap.parse_args()

    print(f"== Runtime monitor: {a.bench} ==")
    allon = B.build(a.bench)
    ref = B.build(a.bench, disable=B.IDS, name="reference")
    m = B.load_map(allon)
    R = Runner(fix_freq=a.fix_freq)
    proto = R.protocol(a.runs, a.warmup)
    print("Noise protocol: " + "; ".join(f"{k}={v}" for k, v in proto.items()))
    data = R.measure({"all-on": allon["exe"], "reference": ref["exe"]}, allon["args"], a.runs, a.warmup)

    status_c, ctr = R.counters(allon["exe"], allon["args"])
    nsamp, share = R.sample(allon["exe"], allon["args"], m)

    report = {"benchmark": a.bench, "protocol": proto, "counters_status": status_c, "regions": {},
              "sampling": {"total_samples": nsamp, "share": share}}
    print(f"\n{'region':24s} {'all-on us':>12s} {'reference us':>13s} {'cv%':>5s}  status   (time in region per run)")
    queue = []
    for r in B.monitored_regions(m):
        rid = r["region"]
        a_, f_ = data["all-on"].get(rid), data["reference"].get(rid)
        if not a_ or not f_:
            continue
        lo, hi = boot_ci(lambda x, y: x / y, [a_, f_])
        slower = med(a_) > med(f_) * (1 + NOISE_FLOOR) and lo > 1.0
        st = "REGRESSING -> queued for attribution" if slower else "ok"
        if slower:
            queue.append(rid)
        print(f"{rid:24s} {med(a_) / 1e3:12,.1f} {med(f_) / 1e3:13,.1f} {cv(a_) * 100:5.1f}  {st}")
        report["regions"][rid] = {"all_on_ns": med(a_), "reference_ns": med(f_), "cv": cv(a_),
                                  "ratio_ci95": [lo, hi], "status": st,
                                  "counters": ctr.get(rid, {}),
                                  "samples_all_on": a_, "samples_reference": f_}
    print(f"\nCounters ({status_c}):")
    for rid, evs in ctr.items():
        print(f"   {rid:24s} " + ", ".join(f"{k}={v:,.0f}" for k, v in evs.items()))
    print(f"Sampling: {nsamp} samples")
    for reg, s in list(share.items())[:6]:
        print(f"   {reg:28s} {s * 100:5.1f}%")
    report["queue"] = queue
    out = os.path.join(B.bench_dir(a.bench), "monitor.json")
    json.dump(report, open(out, "w"), indent=2)
    print(f"\nQueued for attribution: {queue or 'none'}\nWrote {os.path.relpath(out, B.ROOT)}")


if __name__ == "__main__":
    main()
