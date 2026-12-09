#!/usr/bin/env bash
# TPRR pipeline (v2):
#   provenance compiler (LLVM plugin) -> provenance map -> runtime monitor
#   -> attribution (leave-one-out + top-3 pairs, causal diagnosis, correctness gate,
#      knowledge base: regression memory + cross-CPU transfer + confidence-aware testing)
#   -> selective rollback (minimal change) vs 3 baselines -> hot-swap -> correctness self-test
#
# usage: bash run_review2.sh [full|quick] [o3|unroll8]
#   full    : micro benchmarks + 6 PolyBench kernels, 10 measured runs   (~10 min with o3)
#   quick   : micro benchmarks + gemm, 5 measured runs                   (~1-2 min)
#   o3      : plain -O3 pipeline (default)
#   unroll8 : Review 1 settings, unroll x8 and vector width 4 forced     (results in out2-unroll8/)
# TPRR_KB=0 bash run_review2.sh ...   ignores the knowledge base (tests everything)
set -e
MODE=${1:-full}
PROFILE=${2:-o3}
cd "$(dirname "$0")"

if [ "$(uname)" = Darwin ]; then
  echo "TPRR runs on Linux only. On a Mac, open this folder in its container first:"
  echo "  start Docker Desktop, then in VS Code: Cmd+Shift+P -> 'Dev Containers: Reopen in Container'"
  exit 1
fi

if [ ! -f build/libTPRR.so ] || [ plugin/TPRRPlugin.cpp -nt build/libTPRR.so ]; then
  echo "== Building the TPRR plugin =="
  cmake -S plugin -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_CXX_COMPILER=clang++-18 > /dev/null
  cmake --build build
fi

if [ "$PROFILE" = unroll8 ]; then
  export TPRR_OUT_DIR=out2-unroll8
  export TPRR_OPT_FLAGS="-unroll-count=8 -unroll-runtime -unroll-allow-partial -force-vector-width=4"
fi

RUNS=10; WARM=3
BENCHES="mix regions gemm 2mm syr2k atax jacobi-2d seidel-2d"
if [ "$MODE" = quick ]; then RUNS=5; WARM=2; BENCHES="mix regions gemm"; fi

echo "== Stage 1: provenance compiler + provenance map (gemm) =="
python3 tprr_build.py gemm
echo
echo "== Stage 2: runtime monitor (gemm) =="
python3 tprr_monitor.py gemm --runs $RUNS --warmup $WARM
for b in $BENCHES; do
  echo
  echo "== Stage 3: attribution engine: $b =="
  python3 tprr_attribution.py "$b" --runs $RUNS --warmup $WARM
  echo
  echo "== Stage 4: selective rollback vs baselines: $b =="
  python3 tprr_selective.py "$b" --runs $RUNS --warmup $WARM
done
if [ "$PROFILE" = o3 ]; then
  echo
  echo "== Stage 5: hot-swap prototype =="
  python3 tprr_hotswap.py
  echo
  echo "== Stage 6: correctness gate self-test =="
  python3 tprr_correctness.py --selftest
fi
echo
echo "== Summary =="
python3 tprr_selective.py --summary
echo
echo "== Knowledge base (regression memory, reused on the next run and on other CPUs) =="
python3 tprr_kb.py show
