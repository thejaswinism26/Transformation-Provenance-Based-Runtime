/* Micro benchmark: three regions in ONE program, each wanting different transformations.
 *   region_axpy    : vectorization helps a lot
 *   region_guard   : a rarely-taken expensive branch. The vectorizer if-converts it, so the
 *                    vector code runs the expensive path for every element. With mode 0 the
 *                    branch is never taken and vectorization HURTS; with mode 1 it is always
 *                    taken and vectorization HELPS (same code, different data).
 *   region_stencil : 3-point stencil, vectorization helps
 * One global flag setting cannot be right for all three; per-region rollback can.
 * usage: ./mix [reps=20000] [mode=0]   (prints one DIGEST line per region for the correctness gate) */
#include <stdio.h>
#include <stdlib.h>

#define N 4096

static void region_axpy(float *restrict y, const float *restrict x, float a, int n) {
    for (int i = 0; i < n; i++)
        y[i] = a * x[i] + y[i];
}

static void region_guard(float *restrict out, const float *restrict in, int n) {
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

static void region_stencil(float *restrict out, const float *restrict in, int n) {
    for (int i = 1; i < n - 1; i++)
        out[i] = 0.25f * in[i - 1] + 0.5f * in[i] + 0.25f * in[i + 1];
}

/* Output digest (FNV-1a over the bytes of an array), printed for the correctness gate. */
static unsigned long long digest(const float *p, int n) {
    unsigned long long h = 1469598103934665603ULL;
    const unsigned char *b = (const unsigned char *)p;
    for (long i = 0; i < (long)n * (long)sizeof(float); i++) { h ^= b[i]; h *= 1099511628211ULL; }
    return h;
}

int main(int argc, char **argv) {
    int reps = argc > 1 ? atoi(argv[1]) : 20000;
    int mode = argc > 2 ? atoi(argv[2]) : 0;
    float *x = malloc(N * sizeof(float)), *y = malloc(N * sizeof(float));
    float *g = malloc(N * sizeof(float)), *o = malloc(N * sizeof(float));
    for (int i = 0; i < N; i++) {
        x[i] = i * 0.5f;
        y[i] = i * 0.25f;
        g[i] = mode ? 2.0e9f + i : (float)(i % 1000);
        o[i] = 0;
    }
    for (int r = 0; r < reps; r++) region_axpy(y, x, 1.0001f, N);
    unsigned long long d_axpy = digest(y, N);
    for (int r = 0; r < reps; r++) region_guard(o, g, N);
    unsigned long long d_guard = digest(o, N);
    for (int r = 0; r < reps; r++) region_stencil(y, o, N);
    unsigned long long d_stencil = digest(y, N);
    printf("checksum %f %f\n", y[N / 2], o[N / 3]);
    printf("DIGEST axpy %016llx\nDIGEST guard %016llx\nDIGEST stencil %016llx\n", d_axpy, d_guard, d_stencil);
    return 0;
}
