/* Large code footprint: makes the L1 instruction cache miss.
 *
 * Every other kernel runs a loop of a few hundred bytes, which stays in the L1I
 * (32 KiB) after its first fetch, so instruction prefetchers have nothing to do.
 * codewalk calls --code-kib worth of distinct straight-line functions (generated
 * by gen_code.py into k_code_gen.c, about 256 B each, laid out back to back) in
 * one of these orders, again and again:
 *
 *   seq     f0, f1, f2, ... in address order: a next-line instruction prefetcher
 *           should cover it, and further ahead (degree, distance) should help.
 *   jump    one fixed random order, the same every pass: no address pattern, but
 *           every call goes to the same next function each time, which a
 *           correlating prefetcher (Entangling) can learn.
 *   random  a new random order every pass: nothing can predict the jumps, so it
 *           shows what wasted instruction prefetches cost.
 *   mixed   runs of --run consecutive functions (sequential inside a run), with the
 *           runs in one fixed random order: both kinds of prefetching help.
 *
 * The code footprint is what matters, not the run length: a footprint that fits
 * in L1I (--code-kib=16) misses only on the first pass. Calls go through a table of
 * function pointers; the order is computed with a bijective hash, so no index array
 * adds data traffic. All work is in registers, so the L1D is barely used. */
#include "pfb.h"
#include <string.h>

extern uint64_t (*const pfb_code_fn[])(uint64_t);
extern const int pfb_code_functions;

int k_codewalk(void) {
    long kib    = cli_long("code-kib", 256, "code footprint in KiB (L1I is 32 KiB)");
    const char *order = cli_str("order", "seq", "seq | jump | random | mixed");
    long calls  = cli_long("calls", 32768, "function calls in the ROI (at least 4 passes)");
    long run    = cli_long("run", 8, "mixed: consecutive functions per run");
    cli_done();
    enum { SEQ, JUMP, RANDOM, MIXED } mode;
    if (!strcmp(order, "seq")) mode = SEQ;
    else if (!strcmp(order, "jump")) mode = JUMP;
    else if (!strcmp(order, "random")) mode = RANDOM;
    else if (!strcmp(order, "mixed")) mode = MIXED;
    else die("--order must be seq, jump, random or mixed");
    if (kib < 1 || calls < 1 || run < 1) die("--code-kib, --calls and --run must be >= 1");

    /* Function size from the actual layout (the generator places them in order). */
    const int total = pfb_code_functions;
    const uintptr_t first = (uintptr_t)pfb_code_fn[0], last = (uintptr_t)pfb_code_fn[total - 1];
    if (last <= first) die("generated functions are not laid out in order; rebuild k_code_gen.c");
    const double fbytes = (double)(last - first) / (double)(total - 1);
    long n = (long)(kib * 1024.0 / fbytes + 0.5);
    if (n < 2) n = 2;
    if (n > total) {
        warn("--code-kib=%ld needs %ld functions; only %d generated (%.0f KiB), using all",
             kib, n, total, total * fbytes / 1024);
        n = total;
    }
    if (mode == MIXED && n % run) n -= n % run;     /* whole runs only */
    long passes = (calls + n - 1) / n;
    if (passes < 4) passes = 4;
    const int bits = log2_ceil((uint64_t)n);
    const long runs = mode == MIXED ? n / run : 0;
    const int rbits = runs ? log2_ceil((uint64_t)runs) : 0;
    const uint64_t key = G.seed * 0x9E3779B97F4A7C15ULL;
    printf("REGION code %#lx %#lx\n", (unsigned long)first, (unsigned long)(first + (uintptr_t)(n * fbytes)));
    info("codewalk: %ld functions of ~%.0f B = %.0f KiB of code, order %s, %ld passes",
         n, fbytes, n * fbytes / 1024, order, passes);
    result_kv("code_kib", "%.0f", n * fbytes / 1024); result_kv("functions", "%ld", n);
    result_kv("order", "%s", order); result_kv("passes", "%ld", passes);
    if (mode == MIXED) result_kv("run", "%ld", run);

    uint64_t x = G.seed;
    pfb_roi_begin();
    for (long p = 0; p < passes; p++) {
        for (long i = 0; i < n; i++) {
            long f;
            switch (mode) {
            case SEQ:    f = i; break;
            case JUMP:   f = (long)perm_n((uint64_t)i, (uint64_t)n, bits, key); break;
            case RANDOM: f = (long)perm_epoch((uint64_t)i, (uint64_t)n, bits, key, (uint64_t)p); break;
            default:     f = (long)perm_n((uint64_t)(i / run), (uint64_t)runs, rbits, key) * run + i % run; break;
            }
            x = pfb_code_fn[f](x);
        }
    }
    pfb_roi_end((uint64_t)(passes * n), x);
    return 0;
}
