/* TPRR runtime monitor.
 *
 * The plugin inserts  __tprr_enter("gemm.c:89:3:loop") / __tprr_exit(...)
 * around every monitored region (outermost monitored loop of each nest).
 * This library is linked into the program and measures each region.
 *
 *   timing    : always on. Entry/exit probes read the time-stamp counter (rdtsc),
 *               converted to ns with a free calibration over the whole run.
 *   counters  : TPRR_COUNTERS=1. perf_event_open counters per region
 *               (cycles, instructions, branch-misses, L1-I misses), read at region
 *               entry/exit. If the CPU exposes no hardware PMU (VMs, some WSL
 *               setups) it falls back to software events and says so.
 *               Run separately from timing runs: the read() syscalls cost ~1 us.
 *   sampling  : TPRR_SAMPLE=<hz> (e.g. 4999). Timer-driven sampler records the program
 *               counter; tprr_map.py maps every sample to a region through the
 *               address ranges in the provenance map.
 *   output    : TPRR_OUT=<file> gets one JSON object; otherwise a summary
 *               goes to stderr. "calls" counts probe entries: LLVM may split one
 *               source loop into several copies (vector body + scalar remainder),
 *               each probed, so compare the total "ns" per run, not ns_per_call.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <link.h>
#include <linux/perf_event.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <time.h>
#include <ucontext.h>
#include <unistd.h>
#if defined(__x86_64__) || defined(__i386__)
#include <x86intrin.h>
#endif

#define MAX_REGIONS 512
#define MAX_DEPTH 64
#define MAX_EVENTS 4
#define HIST_SIZE 65536

static inline uint64_t ticks(void) {
#if defined(__x86_64__) || defined(__i386__)
    return __rdtsc();
#else
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ull + t.tv_nsec;
#endif
}

static uint64_t mono_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ull + t.tv_nsec;
}

typedef struct {
    const char *name;           /* pointer emitted by the plugin (key) */
    uint64_t calls;
    uint64_t ticks;             /* inclusive time in TSC ticks */
    uint64_t ev[MAX_EVENTS];    /* inclusive counter deltas */
} region_t;

typedef struct {
    region_t *r;
    uint64_t t0;
    uint64_t ev0[MAX_EVENTS];
} frame_t;

static region_t g_regions[MAX_REGIONS];
static int g_nregions;
static frame_t g_stack[MAX_DEPTH];
static int g_depth;
static uint64_t g_tsc0, g_ns0;

/* ---- counters ----------------------------------------------------------- */
static int g_counters;          /* 1 if enabled and working */
static int g_group_fd = -1;
static int g_nev;
static const char *g_ev_name[MAX_EVENTS];
static char g_counter_status[160] = "off";

static long perf_open(struct perf_event_attr *a, int group) {
    return syscall(SYS_perf_event_open, a, 0, -1, group, 0);
}

static int open_group(const uint32_t types[], const uint64_t cfgs[], const char *names[], int n) {
    g_group_fd = -1;
    g_nev = 0;
    for (int i = 0; i < n && g_nev < MAX_EVENTS; i++) {
        struct perf_event_attr a;
        memset(&a, 0, sizeof a);
        a.size = sizeof a;
        a.type = types[i];
        a.config = cfgs[i];
        a.exclude_kernel = 1;
        a.exclude_hv = 1;
        a.read_format = PERF_FORMAT_GROUP;
        a.disabled = g_group_fd < 0;
        long fd = perf_open(&a, g_group_fd);
        if (fd < 0)
            continue;
        if (g_group_fd < 0)
            g_group_fd = (int)fd;
        g_ev_name[g_nev++] = names[i];
    }
    return g_nev;
}

static void counters_init(void) {
    const uint32_t hw_t[] = {PERF_TYPE_HARDWARE, PERF_TYPE_HARDWARE, PERF_TYPE_HARDWARE,
                             PERF_TYPE_HW_CACHE};
    const uint64_t hw_c[] = {PERF_COUNT_HW_CPU_CYCLES, PERF_COUNT_HW_INSTRUCTIONS,
                             PERF_COUNT_HW_BRANCH_MISSES,
                             PERF_COUNT_HW_CACHE_L1I | (PERF_COUNT_HW_CACHE_OP_READ << 8) |
                                 (PERF_COUNT_HW_CACHE_RESULT_MISS << 16)};
    const char *hw_n[] = {"cycles", "instructions", "branch_misses", "l1i_misses"};
    if (open_group(hw_t, hw_c, hw_n, 4) > 0) {
        snprintf(g_counter_status, sizeof g_counter_status, "hardware (%d events)", g_nev);
    } else {
        int err = errno;
        const uint32_t sw_t[] = {PERF_TYPE_SOFTWARE, PERF_TYPE_SOFTWARE, PERF_TYPE_SOFTWARE};
        const uint64_t sw_c[] = {PERF_COUNT_SW_TASK_CLOCK, PERF_COUNT_SW_PAGE_FAULTS,
                                 PERF_COUNT_SW_CONTEXT_SWITCHES};
        const char *sw_n[] = {"task_clock_ns", "page_faults", "context_switches"};
        if (open_group(sw_t, sw_c, sw_n, 3) > 0)
            snprintf(g_counter_status, sizeof g_counter_status,
                     "software fallback: no hardware PMU (%s)", strerror(err));
        else {
            snprintf(g_counter_status, sizeof g_counter_status, "unavailable (%s)",
                     strerror(errno));
            return;
        }
    }
    ioctl(g_group_fd, PERF_EVENT_IOC_RESET, PERF_IOC_FLAG_GROUP);
    ioctl(g_group_fd, PERF_EVENT_IOC_ENABLE, PERF_IOC_FLAG_GROUP);
    g_counters = 1;
}

static inline void counters_read(uint64_t out[MAX_EVENTS]) {
    uint64_t buf[1 + MAX_EVENTS];
    if (read(g_group_fd, buf, sizeof buf) <= 0) {
        memset(out, 0, sizeof(uint64_t) * MAX_EVENTS);
        return;
    }
    for (int i = 0; i < g_nev; i++)
        out[i] = buf[1 + i];
}

/* ---- sampling ------------------------------------------------------------ */
static int g_sampling;
static int g_sample_hz;
static uintptr_t g_base;        /* load bias of the main executable (PIE) */
static uintptr_t g_hist_key[HIST_SIZE];
static uint32_t g_hist_cnt[HIST_SIZE];
static uint64_t g_samples, g_samples_dropped;
static uint64_t g_samples_in_region[MAX_REGIONS];

static int base_cb(struct dl_phdr_info *info, size_t size, void *data) {
    (void)size;
    *(uintptr_t *)data = info->dlpi_addr;   /* first entry = main program */
    return 1;
}

static void on_prof(int sig, siginfo_t *si, void *uc_) {
    (void)sig;
    (void)si;
#if defined(__x86_64__)
    ucontext_t *uc = (ucontext_t *)uc_;
    uintptr_t pc = (uintptr_t)uc->uc_mcontext.gregs[REG_RIP] - g_base;
#elif defined(__aarch64__)          /* ARM Linux, e.g. Docker on Apple Silicon */
    ucontext_t *uc = (ucontext_t *)uc_;
    uintptr_t pc = (uintptr_t)uc->uc_mcontext.pc - g_base;
#else
    (void)uc_;
    uintptr_t pc = 0;
#endif
    g_samples++;
    if (g_depth > 0)
        g_samples_in_region[g_stack[g_depth - 1].r - g_regions]++;
    uint32_t h = (uint32_t)((pc * 0x9E3779B97F4A7C15ull) >> 48) & (HIST_SIZE - 1);
    for (int probe = 0; probe < 64; probe++, h = (h + 1) & (HIST_SIZE - 1)) {
        if (g_hist_key[h] == pc || g_hist_cnt[h] == 0) {
            g_hist_key[h] = pc;
            g_hist_cnt[h]++;
            return;
        }
    }
    g_samples_dropped++;
}

static timer_t g_timer;

static void sampling_init(int hz) {
    dl_iterate_phdr(base_cb, &g_base);
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_sigaction = on_prof;
    sa.sa_flags = SA_SIGINFO | SA_RESTART;
    sigaction(SIGPROF, &sa, NULL);
    /* High-resolution POSIX timer (ITIMER_PROF only ticks at the kernel HZ, which
       is too coarse for millisecond-long kernels). The program is pinned and
       CPU-bound, so wall-clock sampling = CPU-time sampling here. */
    struct sigevent sev;
    memset(&sev, 0, sizeof sev);
    sev.sigev_notify = SIGEV_SIGNAL;
    sev.sigev_signo = SIGPROF;
    if (timer_create(CLOCK_MONOTONIC, &sev, &g_timer) != 0)
        return;
    long ns = 1000000000L / hz;
    struct itimerspec it;
    it.it_interval.tv_sec = ns / 1000000000L;
    it.it_interval.tv_nsec = ns % 1000000000L;
    it.it_value = it.it_interval;
    timer_settime(g_timer, 0, &it, NULL);
    g_sampling = 1;
    g_sample_hz = hz;
}

/* ---- probes ------------------------------------------------------------- */
static region_t *lookup(const char *name) {
    /* Pointer key; a handful of regions per program, so a linear scan is fine
       and keeps the probe branch-predictable. */
    for (int i = 0; i < g_nregions; i++)
        if (g_regions[i].name == name)
            return &g_regions[i];
    if (g_nregions == MAX_REGIONS)
        return NULL;
    g_regions[g_nregions].name = name;
    return &g_regions[g_nregions++];
}

void __tprr_enter(const char *name) {
    if (g_depth >= MAX_DEPTH)
        return;
    region_t *r = lookup(name);
    if (!r)
        return;
    frame_t *f = &g_stack[g_depth];
    f->r = r;
    if (g_counters)
        counters_read(f->ev0);
    g_depth++;
    f->t0 = ticks();
}

void __tprr_exit(const char *name) {
    uint64_t t1 = ticks();
    if (g_depth == 0)
        return;
    frame_t *f = &g_stack[g_depth - 1];
    if (f->r->name != name)      /* unbalanced (longjmp etc.): ignore */
        return;
    g_depth--;
    f->r->calls++;
    f->r->ticks += t1 - f->t0;
    if (g_counters) {
        uint64_t ev1[MAX_EVENTS];
        counters_read(ev1);
        for (int i = 0; i < g_nev; i++)
            f->r->ev[i] += ev1[i] - f->ev0[i];
    }
}

/* ---- startup / report ---------------------------------------------------- */
__attribute__((constructor)) static void tprr_init(void) {
    const char *c = getenv("TPRR_COUNTERS");
    if (c && *c == '1')
        counters_init();
    const char *s = getenv("TPRR_SAMPLE");
    if (s && atoi(s) > 0)
        sampling_init(atoi(s) == 1 ? 997 : atoi(s));
    g_ns0 = mono_ns();
    g_tsc0 = ticks();
}

static void json_str(FILE *f, const char *s) {
    fputc('"', f);
    for (; *s; s++) {
        if (*s == '"' || *s == '\\')
            fputc('\\', f);
        fputc(*s, f);
    }
    fputc('"', f);
}

__attribute__((destructor)) static void tprr_report(void) {
    uint64_t tsc1 = ticks(), ns1 = mono_ns();
    if (g_sampling)
        timer_delete(g_timer);
    double wall = (double)(ns1 - g_ns0);
    double tpn = wall > 0 ? (double)(tsc1 - g_tsc0) / wall : 1.0; /* ticks per ns */
    const char *path = getenv("TPRR_OUT");
    FILE *f = path ? fopen(path, "w") : NULL;
    if (!f) {
        for (int i = 0; i < g_nregions; i++) {
            region_t *r = &g_regions[i];
            fprintf(stderr, "TPRR region %s total_us %.1f entries %llu\n", r->name,
                    r->ticks / tpn / 1000.0, (unsigned long long)r->calls);
        }
        return;
    }
    fprintf(f, "{\n  \"wall_ns\": %.0f,\n  \"ticks_per_ns\": %.6f,\n", wall, tpn);
    fprintf(f, "  \"counters_status\": ");
    json_str(f, g_counter_status);
    fprintf(f, ",\n  \"regions\": {");
    for (int i = 0; i < g_nregions; i++) {
        region_t *r = &g_regions[i];
        double ns = r->ticks / tpn;
        fprintf(f, "%s\n    ", i ? "," : "");
        json_str(f, r->name);
        fprintf(f, ": {\"calls\": %llu, \"ns\": %.1f, \"ns_per_call\": %.3f",
                (unsigned long long)r->calls, ns, r->calls ? ns / r->calls : 0.0);
        if (g_counters) {
            fprintf(f, ", \"counters\": {");
            for (int e = 0; e < g_nev; e++)
                fprintf(f, "%s\"%s\": %llu", e ? ", " : "", g_ev_name[e],
                        (unsigned long long)r->ev[e]);
            fprintf(f, "}");
        }
        if (g_sampling)
            fprintf(f, ", \"samples_while_active\": %llu",
                    (unsigned long long)g_samples_in_region[i]);
        fprintf(f, "}");
    }
    fprintf(f, "\n  }");
    if (g_sampling) {
        fprintf(f, ",\n  \"sampling\": {\"hz\": %d, \"base\": \"0x%lx\", \"total\": %llu, "
                   "\"dropped\": %llu, \"pc_hist\": [",
                g_sample_hz, (unsigned long)g_base, (unsigned long long)g_samples,
                (unsigned long long)g_samples_dropped);
        int first = 1;
        for (int h = 0; h < HIST_SIZE; h++)
            if (g_hist_cnt[h]) {
                fprintf(f, "%s[%lu, %u]", first ? "" : ", ", (unsigned long)g_hist_key[h],
                        g_hist_cnt[h]);
                first = 0;
            }
        fprintf(f, "]}");
    }
    fprintf(f, "\n}\n");
    fclose(f);
}
