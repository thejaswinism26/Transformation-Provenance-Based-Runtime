#include <stdio.h>
#include <stdlib.h>
#define N 4096

static inline float scale(float x, float k) { return x * k + 1.0f; }

__attribute__((noinline))
void kernel(float *restrict a, float *restrict b, float *restrict c,
            int n, float k, float m) {
    for (int i = 0; i < n; i++) {
        float inv = k * m + 3.0f;          /* loop-invariant: LICM candidate  */
        c[i] = scale(a[i], inv) + b[i];    /* scale(): inlining candidate     */
    }
}

int main(void) {
    float *a = malloc(N * sizeof(float));
    float *b = malloc(N * sizeof(float));
    float *c = malloc(N * sizeof(float));
    for (int i = 0; i < N; i++) { a[i] = i * 0.5f; b[i] = i * 0.25f; }
    for (int r = 0; r < 200000; r++) kernel(a, b, c, N, 1.0001f, 0.9999f);
    printf("%f\n", c[N / 2]);
    return 0;
}