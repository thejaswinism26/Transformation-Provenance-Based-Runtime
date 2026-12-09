/* Rarely-taken expensive branch: vectorization if-converts it, so every
   lane pays for the divisions even when the branch is never taken. */
__attribute__((noinline))
void guarded(float *restrict in, float *restrict out, int n) {
    for (int i = 0; i < n; i++) {
        float x = in[i];
        if (x > 1.0e9f) {
            float y = x / (x + 1.0f);
            y = y / (y + 2.0f);
            y = y / (y + 3.0f);
            y = y / (y + 4.0f);
            y = y / (y + 5.0f);
            y = y / (y + 6.0f);
            out[i] = y;
        } else {
            out[i] = x * 2.0f;
        }
    }
}
