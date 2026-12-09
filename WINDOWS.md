# Running TPRR on Windows (WSL)

TPRR needs Linux. On Windows it runs in WSL (Windows Subsystem for Linux), which is free and built into
Windows 10/11. About 15 minutes the first time.

## 1. Install Ubuntu 24.04 (once)
Open **PowerShell as Administrator** (Start menu, type PowerShell, right-click, Run as administrator):

    wsl --install -d Ubuntu-24.04

Restart the PC if asked. An **Ubuntu** window opens: pick a username and password (typing the password
shows nothing; that is normal). If you already had WSL, the command above just adds Ubuntu 24.04;
open it from the Start menu ("Ubuntu 24.04").

## 2. Unzip the project inside Ubuntu
In the Ubuntu window (replace `YourName` with your Windows user name):

    sudo apt-get update && sudo apt-get install -y unzip
    cd ~
    unzip /mnt/c/Users/YourName/Downloads/TPRR_review2.zip
    cd TPRR

Keep the project in Ubuntu's home folder (`~/TPRR`), not on the C: drive: much faster, no permission issues.

## 3. Set up and run
    bash setup.sh                 # installs LLVM 18 and builds the plugin (~5 min)
    bash run_review2.sh quick     # smoke test, ~1 min: checks everything works (only 5 runs per variant)
    bash run_review2.sh full      # the real run for the review, ~10 min (10 runs per variant, all kernels)

Use `full` for any numbers you show: with only 5 runs, quick mode can miss a harmful pass.
Review 1 prototype: `bash run_all.sh`

## 4. Optional: VS Code
Install VS Code on Windows and its **WSL** extension. Then in the Ubuntu window, inside `~/TPRR`:

    code .

VS Code opens connected to Ubuntu (bottom-left shows "WSL: Ubuntu-24.04"). **Ctrl+Shift+B** runs the quick
pipeline; Ctrl+Shift+P, "Tasks: Run Task" lists the other steps (provenance map, monitor, attribution,
hot-swap demo, results table).

## What to expect
- The first run on a new laptop prints "NOT TESTED: transfer ... from Intel(R) Xeon ..." for some variants: that is
  the knowledge base reusing results from the machine it was seeded on (cross-CPU transfer). Run `full` a second
  time and those become "memory: this CPU" and even fewer variants are measured. To test everything instead:
  `TPRR_KB=0 bash run_review2.sh full`.
- "Correctness gate: N/N variants produce output identical ..." should always say N/N. Stage 6 shows one
  configuration being REJECTED on purpose (a fake faster-but-wrong optimization): that is the self-test passing.
- "Counters (software fallback ...)" or "unavailable": WSL usually hides hardware counters. Fine; timing works.
- "cpu_frequency=not exposed": normal in WSL; the tool relies on medians and confidence intervals.
- Results go to `out2/`; `out2/summary.md` is the table (right-click, Open Preview in VS Code).
- For best timing: laptop plugged in, other heavy apps closed.
