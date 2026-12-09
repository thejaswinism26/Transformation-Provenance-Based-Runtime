/* TPRR hot-swap runtime (prototype). See tprr_swap.h. */
#define _GNU_SOURCE
#include "tprr_swap.h"
#include <dlfcn.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_SLOTS 32

typedef struct {
    const char *name;
    void **slot;          /* the trampoline pointer the program calls through */
    void *original;       /* function compiled into the program */
    void *handle;         /* dlopen handle of the currently loaded copy, if any */
    char source[512];     /* "original" or the .so path */
} swap_t;

static swap_t g_slots[MAX_SLOTS];
static int g_nslots;
volatile sig_atomic_t tprr_swap_pending;

static void on_usr1(int sig) {
    (void)sig;
    tprr_swap_pending = 1;
}

static swap_t *find(const char *name) {
    for (int i = 0; i < g_nslots; i++)
        if (strcmp(g_slots[i].name, name) == 0)
            return &g_slots[i];
    return NULL;
}

void tprr_swap_register(const char *name, void **slot) {
    if (g_nslots == 0) {
        struct sigaction sa;
        memset(&sa, 0, sizeof sa);
        sa.sa_handler = on_usr1;
        sa.sa_flags = SA_RESTART;
        sigaction(SIGUSR1, &sa, NULL);
    }
    if (g_nslots == MAX_SLOTS || find(name))
        return;
    swap_t *s = &g_slots[g_nslots++];
    s->name = name;
    s->slot = slot;
    s->original = *slot;
    strcpy(s->source, "original");
}

int tprr_swap_now(const char *name, const char *so_path) {
    swap_t *s = find(name);
    if (!s) {
        fprintf(stderr, "[tprr-swap] unknown region function %s\n", name);
        return -1;
    }
    void *h = dlopen(so_path, RTLD_NOW | RTLD_LOCAL);
    if (!h) {
        fprintf(stderr, "[tprr-swap] dlopen failed: %s\n", dlerror());
        return -1;
    }
    void *fn = dlsym(h, name);
    if (!fn) {
        fprintf(stderr, "[tprr-swap] %s not found in %s\n", name, so_path);
        dlclose(h);
        return -1;
    }
    void *old_handle = s->handle;
    __atomic_store_n(s->slot, fn, __ATOMIC_RELEASE);   /* redirect the trampoline */
    s->handle = h;
    snprintf(s->source, sizeof s->source, "%s", so_path);
    if (old_handle)
        dlclose(old_handle);
    fprintf(stderr, "[tprr-swap] %s -> %s\n", name, so_path);
    return 0;
}

int tprr_swap_undo(const char *name) {
    swap_t *s = find(name);
    if (!s)
        return -1;
    __atomic_store_n(s->slot, s->original, __ATOMIC_RELEASE);
    if (s->handle)
        dlclose(s->handle);
    s->handle = NULL;
    strcpy(s->source, "original");
    fprintf(stderr, "[tprr-swap] %s -> original (undo)\n", name);
    return 0;
}

const char *tprr_swap_current(const char *name) {
    swap_t *s = find(name);
    return s ? s->source : "?";
}

/* Called at a safe point (next TPRR_CALL) after SIGUSR1. */
void tprr_swap_service(void) {
    tprr_swap_pending = 0;
    const char *req = getenv("TPRR_SWAP_REQ");
    FILE *f = req ? fopen(req, "r") : NULL;
    if (!f)
        return;
    /* one request per line: "<function> <path to .so>" or "undo <function>";
       the path is the rest of the line, so it may contain spaces */
    char line[1024];
    while (fgets(line, sizeof line, f)) {
        line[strcspn(line, "\r\n")] = 0;
        char *sp = strchr(line, ' ');
        if (!sp)
            continue;
        *sp = 0;
        const char *arg = sp + 1;
        if (strcmp(line, "undo") == 0)
            tprr_swap_undo(arg);
        else
            tprr_swap_now(line, arg);
    }
    fclose(f);
}
