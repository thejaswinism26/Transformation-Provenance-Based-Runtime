/* Workload driver + runtime monitor: times each region in-process.
   usage: ./prog <n> <reps> [mode]   mode 0: guarded branch never taken, 1: always taken
   prints lines:  REGION <name> <ns_per_call>   */
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

void kernel(float *, float *, float *, int, float, float);
void stencil(float *, float *, int);
void guarded(float *, float *, int);

/* Correctness gate: with TPRR_DUMP set, print a digest of the output after each region. */
static unsigned long long digest(const float *p, int n) {
    unsigned long long h = 1469598103934665603ULL;
    const unsigned char *b = (const unsigned char *)p;
    for (long i = 0; i < (long)n * (long)sizeof(float); i++) { h ^= b[i]; h *= 1099511628211ULL; }
    return h;
}

static double now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e9 + t.tv_nsec;
}

int main(int argc, char **argv) {
    int n = argc > 1 ? atoi(argv[1]) : 4096;
    long reps = argc > 2 ? atol(argv[2]) : 20000;
    int mode = argc > 3 ? atoi(argv[3]) : 0;
    float *a = malloc((n + 2) * sizeof(float));
    float *b = malloc((n + 2) * sizeof(float));
    float *c = malloc((n + 2) * sizeof(float));
    for (int i = 0; i < n + 2; i++) { a[i] = mode ? 2.0e9f + i : i * 0.5f; b[i] = i * 0.25f; c[i] = 0; }

    int dump = getenv("TPRR_DUMP") != NULL;   /* timing runs: never set */
    double t0 = now_ns();
    for (long r = 0; r < reps; r++) kernel(a, b, c, n, 1.0001f, 0.9999f);
    double t1 = now_ns();
    if (dump) fprintf(stderr, "DIGEST kernel %016llx\n", digest(c, n + 2));
    for (long r = 0; r < reps; r++) stencil(a, c, n);
    double t2 = now_ns();
    if (dump) fprintf(stderr, "DIGEST stencil %016llx\n", digest(c, n + 2));
    for (long r = 0; r < reps; r++) guarded(a, c, n);
    double t3 = now_ns();
    if (dump) fprintf(stderr, "DIGEST guarded %016llx\n", digest(c, n + 2));

    printf("REGION kernel %.3f\n",  (t1 - t0) / reps);
    printf("REGION stencil %.3f\n", (t2 - t1) / reps);
    printf("REGION guarded %.3f\n", (t3 - t2) / reps);
    fprintf(stderr, "checksum %f\n", c[n / 2]);
    return 0;
}
