static inline float scale(float x, float k) { return x * k + 1.0f; }

__attribute__((noinline))
void kernel(float *restrict a, float *restrict b, float *restrict c,
            int n, float k, float m) {
    for (int i = 0; i < n; i++) {
        float inv = k * m + 3.0f;          /* loop-invariant: LICM candidate */
        c[i] = scale(a[i], inv) + b[i];    /* scale(): inlining candidate    */
    }
}
