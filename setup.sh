#!/usr/bin/env bash
# One-time setup on Ubuntu: WSL on Windows (recommended: Ubuntu 24.04) or native Linux.
# Installs LLVM 18 + build tools and builds the TPRR plugin.   usage:  bash setup.sh
set -e
cd "$(dirname "$0")"
sudo apt-get update
sudo apt-get install -y build-essential cmake make python3 git unzip wget ca-certificates \
     lsb-release gnupg software-properties-common
if ! apt-cache show llvm-18-dev > /dev/null 2>&1; then
  echo "LLVM 18 is not in this Ubuntu's package list (older than 24.04): adding apt.llvm.org ..."
  wget -qO /tmp/llvm.sh https://apt.llvm.org/llvm.sh
  sudo bash /tmp/llvm.sh 18
fi
sudo apt-get install -y llvm-18 llvm-18-dev clang-18
opt-18 --version | head -2
cmake -S plugin -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_CXX_COMPILER=clang++-18
cmake --build build
echo
echo "Setup done. Now run:  bash run_review2.sh quick     (or: bash run_all.sh for the Review 1 prototype)"
