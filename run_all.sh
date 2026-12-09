#!/usr/bin/env bash
# Runs the whole TPRR pipeline from scratch. Usage: ./run_all.sh [mode]   (mode 0 or 1, default 0)
set -e
MODE=${1:-0}
rm -rf out
clang-18 -O1 -Xclang -disable-llvm-passes -S -emit-llvm kernel.c -o kernel.ll
echo "== Stage 1: provenance tracker =="
python3 tprr_track.py kernel.ll
echo; echo "== Stage 2: monitor + attribution =="
python3 tprr_attribute.py 4096 20000 15 "$MODE"
echo; echo "== Stage 3: selective rollback vs baselines =="
python3 tprr_rollback.py 15
