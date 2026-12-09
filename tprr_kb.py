#!/usr/bin/env python3
"""TPRR - knowledge base                                     [features 3, 4, 5]

One JSON file (knowledge/tprr_kb.json) that remembers every experiment TPRR has run:

  Regression memory (5)   every measured effect (pass off on a region, pair off, a rollback's
                          real gain) and every failed configuration (wrong output, rollback that
                          did not help), keyed by CPU, compiler profile, benchmark source and region.
                          Known failures are not tried again; known results need not be re-measured.
  Cross-target transfer (4) results from OTHER CPUs are reused as a prior for this CPU, with the
                          uncertainty widened by how different the CPUs are:
                              same ISA + same vector width : +- max( 5, 25% of the effect)
                              same ISA, other vector width : +- max(10, 50% of the effect)
                              different ISA (x86 <-> ARM)  : +- max(25, 100% of the effect)
  Confidence-aware (3)    a decision is taken WITHOUT testing only if the predicted effect is
                          clear of the 2% threshold even after adding its uncertainty:
                              lower bound > +2%  -> harmful, apply the rollback (verified later)
                              upper bound < +2%  -> not harmful, keep the pass
                              otherwise          -> test it (build + measure)
                          Memory from this same CPU is trusted only if the region's all-on time
                          now is within 30% of what it was then (otherwise the data changed: re-test).

usage: python3 tprr_kb.py show             what is stored, per CPU
       python3 tprr_kb.py where            this machine's CPU fingerprint
       python3 tprr_kb.py forget-target    drop everything measured on this CPU
"""
import argparse, datetime, hashlib, json, os, platform, re, sys
import tprr_build as B

KB_PATH = os.environ.get("TPRR_KB_FILE", os.path.join(B.ROOT, "knowledge", "tprr_kb.json"))
THRESH = 2.0
STALE = 0.30
MARGIN = {1: (5.0, 0.25), 2: (10.0, 0.50), 3: (25.0, 1.00)}
CLASS_NAME = {0: "memory (this CPU)", 1: "transfer: same ISA, same vector width",
              2: "transfer: same ISA, other vector width", 3: "transfer: other ISA"}


def _sha(s):
    return hashlib.sha1(s.encode()).hexdigest()


def target_info():
    """Fingerprint of this CPU: ISA, model, widest vector unit."""
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    cpu, flags = "", ""
    try:
        txt = open("/proc/cpuinfo").read()
        m = re.search(r"^model name\s*:\s*(.+)$", txt, re.M)
        if m:
            cpu = m.group(1).strip()
        else:
            parts = [re.search(rf"^{k}\s*:\s*(\S+)", txt, re.M) for k in ("CPU implementer", "CPU part")]
            cpu = "ARM " + "/".join(p.group(1) for p in parts if p) if any(parts) else ""
        m = re.search(r"^(flags|Features)\s*:\s*(.+)$", txt, re.M)
        flags = m.group(2) if m else ""
    except OSError:
        pass
    fl = set(flags.split())
    if machine == "x86_64":
        vec = 512 if "avx512f" in fl else 256 if "avx2" in fl or "avx" in fl else 128
    elif machine == "aarch64":
        vec = "sve" if "sve" in fl else 128
    else:
        vec = 0
    cpu = re.sub(r"\s+", " ", cpu) or "unknown CPU"
    over = os.environ.get("TPRR_TARGET_OVERRIDE")       # test hook: pretend to be another CPU
    if over:
        cpu = over
    info = {"machine": machine, "cpu": cpu, "vector_bits": vec}
    info["id"] = _sha(json.dumps(info, sort_keys=True))[:10]
    return info


def profile_key():
    """Compiler profile: same flags and dataset (the -march/-mcpu=native part is the target)."""
    cflags = ["native" if f in ("-march=native", "-mcpu=native") else f for f in B.CFLAGS]
    d = {"opt_flags": B.OPT_FLAGS, "dataset": B.DATASET, "cflags": cflags, "llvm": 18}
    label = "o3" if not B.OPT_FLAGS else ("unroll8" if "-unroll-count=8" in B.OPT_FLAGS else "custom")
    return _sha(json.dumps(d, sort_keys=True))[:8], label


def source_key(bench):
    h = hashlib.sha1()
    for f in B.source_files(bench):
        h.update(open(f, "rb").read())
    return h.hexdigest()[:12]


def similarity(a, b):
    if a["id"] == b["id"]:
        return 0
    if a["machine"] != b["machine"]:
        return 3
    return 1 if a["vector_bits"] == b["vector_bits"] else 2


class KB:
    def __init__(self, enabled=True, path=KB_PATH):
        self.enabled = enabled and os.environ.get("TPRR_KB", "1") != "0"
        self.path = path
        self.target = target_info()
        self.profile, self.profile_label = profile_key()
        self.db = {"version": 1, "targets": {}, "entries": {}}
        if self.enabled and os.path.exists(path):
            try:
                self.db = json.load(open(path))
            except (OSError, ValueError):
                print(f"   knowledge base unreadable ({path}); starting a new one")
        self.stats = {"memory": 0, "transfer": 0, "tested": 0, "skipped_failed": 0}

    # ---- keys ------------------------------------------------------------------------
    def _key(self, tid, bench, src, region, kind, config):
        return "|".join([tid, self.profile, bench, src, region, kind, config])

    # ---- write -----------------------------------------------------------------------
    def record(self, bench, region, kind, config, effect, ci, verdict, n=0, all_on_ns=None, note=""):
        if not self.enabled:
            return
        src = source_key(bench)
        self.db["targets"][self.target["id"]] = {k: self.target[k] for k in ("machine", "cpu", "vector_bits")}
        self.db["entries"][self._key(self.target["id"], bench, src, region, kind, config)] = {
            "target": self.target["id"], "profile": self.profile, "profile_label": self.profile_label,
            "bench": bench, "src": src, "region": region, "kind": kind, "config": config,
            "effect_pct": round(effect, 3) if effect is not None else None,
            "ci95": [round(ci[0], 3), round(ci[1], 3)] if ci else None,
            "verdict": verdict, "n": n, "all_on_ns": all_on_ns, "note": note,
            "when": datetime.date.today().isoformat()}

    def save(self):
        if not self.enabled:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        json.dump(self.db, open(tmp, "w"), indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    # ---- read ------------------------------------------------------------------------
    def _matching(self, bench, region, kind, config):
        src = source_key(bench)
        for e in self.db["entries"].values():
            if (e["profile"] == self.profile and e["bench"] == bench and e["src"] == src
                    and e["region"] == region and e["kind"] == kind and e["config"] == config):
                yield e

    def known_failure(self, bench, region, kind, config):
        """Regression memory: this exact configuration failed before on this CPU."""
        if not self.enabled:
            return None
        for e in self._matching(bench, region, kind, config):
            if e["target"] == self.target["id"] and e["verdict"] in ("incorrect", "no_gain"):
                return e
        return None

    def predict(self, bench, region, kind, config, all_on_ns=None):
        """Predicted effect (percent, + = the pass slows the region / the rollback speeds it up)
        with an uncertainty interval, from memory (this CPU) or transfer (other CPUs)."""
        if not self.enabled:
            return None
        found = [e for e in self._matching(bench, region, kind, config)
                 if e["effect_pct"] is not None and e["ci95"]]
        same = [e for e in found if e["target"] == self.target["id"]]
        if same:
            e = max(same, key=lambda e: e["when"])
            if all_on_ns and e.get("all_on_ns") and abs(all_on_ns - e["all_on_ns"]) > STALE * e["all_on_ns"]:
                return {"stale": True, "source": "memory is stale (region time changed by "
                        f"{(all_on_ns / e['all_on_ns'] - 1) * 100:+.0f}%): re-test"}
            return {"mean": e["effect_pct"], "lo": e["ci95"][0], "hi": e["ci95"][1], "cls": 0,
                    "source": f"memory: this CPU, {e['when']}"}
        others = []
        for e in found:
            t = self.db["targets"].get(e["target"])
            if t:
                others.append((similarity(self.target, {**t, "id": e["target"]}), e, t))
        if not others:
            return None
        cls = min(c for c, _, _ in others)
        use = [(e, t) for c, e, t in others if c == cls]
        mean = sum(e["effect_pct"] for e, _ in use) / len(use)
        hw = max((e["ci95"][1] - e["ci95"][0]) / 2 for e, _ in use)
        base, frac = MARGIN[cls]
        margin = max(base, frac * abs(mean))
        lo = min(e["ci95"][0] for e, _ in use) - margin
        hi = max(e["ci95"][1] for e, _ in use) + margin
        if len(use) == 1:
            lo, hi = min(lo, mean - hw - margin), max(hi, mean + hw + margin)
        names = sorted({t["cpu"] for _, t in use})
        return {"mean": mean, "lo": lo, "hi": hi, "cls": cls,
                "source": f"{CLASS_NAME[cls]} from {', '.join(names)} (+-{margin:.0f} pts added)"}

    @staticmethod
    def confident(pred, thresh=THRESH):
        """'harmful' / 'not harmful' if the prediction clears the threshold despite its
        uncertainty, else None (= must be tested)."""
        if not pred or pred.get("stale"):
            return None
        if pred["lo"] > thresh:
            return "harmful"
        if pred["hi"] < thresh:
            return "not harmful"
        return None

    def summary_lines(self):
        ents = list(self.db["entries"].values())
        out = []
        for tid, t in sorted(self.db["targets"].items()):
            mine = [e for e in ents if e["target"] == tid]
            fails = [e for e in mine if e["verdict"] in ("incorrect", "no_gain")]
            harm = [e for e in mine if e["verdict"] in ("harmful", "confirmed")]
            here = "  <- this machine" if tid == self.target["id"] else ""
            out.append(f"   {t['cpu'][:44]:44s} ({t['machine']}, {t['vector_bits']}-bit): {len(mine):4d} results, "
                       f"{len(harm):3d} regressions found, {len(fails):3d} failed configs{here}")
        return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="show", choices=["show", "where", "forget-target"])
    a = ap.parse_args()
    kb = KB()
    if a.cmd == "where":
        print(json.dumps(kb.target, indent=2))
        return
    if a.cmd == "forget-target":
        before = len(kb.db["entries"])
        kb.db["entries"] = {k: e for k, e in kb.db["entries"].items() if e["target"] != kb.target["id"]}
        kb.db["targets"].pop(kb.target["id"], None)
        kb.save()
        print(f"removed {before - len(kb.db['entries'])} results measured on this CPU")
        return
    print(f"Knowledge base: {os.path.relpath(KB_PATH, B.ROOT)}  ({len(kb.db['entries'])} results, "
          f"{len(kb.db['targets'])} CPU(s))")
    print("\n".join(kb.summary_lines()) or "   (empty)")
    print(f"This machine: {kb.target['cpu']} ({kb.target['machine']}, {kb.target['vector_bits']}-bit vectors)")


if __name__ == "__main__":
    main()
