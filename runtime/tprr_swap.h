/* TPRR hot-swap support (prototype, Review 2: "in progress").
 *
 * A swappable region function is called through a trampoline pointer instead of
 * directly, so a rebuilt copy (same function, one transformation rolled back) can be
 * loaded from a shared object with dlopen while the program keeps running.
 *
 *   TPRR_SWAPPABLE(region_guard, void, (float *, const float *, int));
 *   ...
 *   TPRR_CALL(region_guard)(out, in, n);      // call through the trampoline
 *
 * A swap is requested from outside: write "name /path/to/lib.so" lines into the
 * file named by TPRR_SWAP_REQ, then send SIGUSR1. The swap itself happens at the
 * next TPRR_CALL (a safe point), never inside the signal handler, because dlopen is
 * not async-signal-safe.  "undo name" restores the original function.
 *
 * Done:      steps 1-2 of slide 10 (rebuild flagged function as .so, dlopen + redirect)
 * Remaining: step 3 (keep monitoring, undo automatically if not faster),
 *            step 4 (log the decision for the next full compile)
 */
#ifndef TPRR_SWAP_H
#define TPRR_SWAP_H
#include <signal.h>

extern volatile sig_atomic_t tprr_swap_pending;
void tprr_swap_register(const char *name, void **slot);
void tprr_swap_service(void);
int tprr_swap_now(const char *name, const char *so_path);
int tprr_swap_undo(const char *name);
const char *tprr_swap_current(const char *name);

static inline void tprr_swap_point(void) {
    if (__builtin_expect(tprr_swap_pending, 0))
        tprr_swap_service();
}

#define TPRR_SWAPPABLE(name, ret, params)                                          \
    ret (*name##__tprr_slot) params = name;                                        \
    __attribute__((constructor)) static void name##__tprr_reg(void) {              \
        tprr_swap_register(#name, (void **)&name##__tprr_slot);                    \
    }

#define TPRR_CALL(name) (tprr_swap_point(), name##__tprr_slot)

#endif
