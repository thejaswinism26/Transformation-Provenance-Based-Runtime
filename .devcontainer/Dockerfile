# Ubuntu 24.04 + LLVM 18: the environment TPRR targets.
# Used by VS Code "Dev Containers" (Reopen in Container). Works on Intel and Apple Silicon Macs.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git python3 ca-certificates util-linux \
        clang-18 llvm-18 llvm-18-dev \
    && rm -rf /var/lib/apt/lists/*
