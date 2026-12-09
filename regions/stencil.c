__attribute__((noinline))
void stencil(float *restrict in, float *restrict out, int n) {
    for (int i = 1; i < n - 1; i++)
        out[i] = 0.25f * in[i - 1] + 0.5f * in[i] + 0.25f * in[i + 1];
}
