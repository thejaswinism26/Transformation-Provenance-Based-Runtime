/* Hot-swap demo (prototype). region_guard is the same rarely-taken-branch loop as in
 * mix.c / regions/guarded.c, but it is called through a trampoline pointer, so a
 * rebuilt copy with vectorization rolled back can be loaded while the program runs.
 * The program prints its own per-phase timing so the swap is visible.
 *   usage: ./prog [phases=20] [reps_per_phase=400] [mode=0]
 * Built twice by tprr_hotswap.py: once as the program, once with -DTPRR_SO_ONLY
 * (only region_guard, with the rollback rule) as a shared object. */
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include "tprr_swap.h"

#define N 4096

__attribute__((noinline))
void region_guard(float *restrict out, const float *restrict in, int n) {
    for (int i = 0; i < n; i++) {
        float v = in[i];
        if (v > 1.0e9f) {
            v = v / 3.0f;  v = v / 1.7f; v = v / 1.3f; v = v / 1.1f;
            v = v / 0.9f;  v = v / 0.7f; v = v / 1.9f; v = v / 2.3f;
            v = v / 1.05f; v = v / 0.95f; v = v / 1.15f; v = v / 0.85f;
        }
        out[i] = v;
    }
}

#ifndef TPRR_SO_ONLY
TPRR_SWAPPABLE(region_guard, void, (float *restrict, const float *restrict, int))

static double now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e9 + t.tv_nsec;
}

int main(int argc, char **argv) {
    int phases = argc > 1 ? atoi(argv[1]) : 20;
    int reps = argc > 2 ? atoi(argv[2]) : 400;
    int mode = argc > 3 ? atoi(argv[3]) : 0;
    float *g = malloc(N * sizeof(float)), *o = malloc(N * sizeof(float));
    for (int i = 0; i < N; i++)
        g[i] = mode ? 2.0e9f + i : (float)(i % 1000);
    for (int p = 0; p < phases; p++) {
        double t0 = now_ns();
        for (int r = 0; r < reps; r++)
            TPRR_CALL(region_guard)(o, g, N);
        double t1 = now_ns();
        printf("PHASE %d %.1f %s\n", p, (t1 - t0) / reps, tprr_swap_current("region_guard"));
        fflush(stdout);
    }
    fprintf(stderr, "checksum %f\n", o[N / 3]);
    return 0;
}
#endif
