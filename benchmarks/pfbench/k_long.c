/* marathon: long, adversarial workloads for online prefetcher learners.
 *
 * The other kernels each run one pattern for a few hundred thousand instructions,
 * which is too short and too steady to judge a learner that tunes the prefetcher
 * while the program runs (e.g. champsim/learning_module). marathon strings the
 * patterns of pfbench and flagbench together for tens of millions of instructions,
 * in schedules chosen to break a learner in specific ways. Every scenario has a
 * known right answer, so a result can be judged, not just compared.
 *
 * Phase primitives (each keeps its position, so a phase resumes where it stopped):
 *   stream    sequential reads over 16 MiB              (aggressive prefetching wins)
 *   stridealt +4/+8-line strides (pfbench stride_alt)     (a low request cap wins)
 *   chase     random linked list, 8 MiB                   (nothing predicts it)
 *   gather    A[B[i]], random A                           (index stream only)
 *   pollute   hot set in L1 + single-use cold runs        (prefetching hurts)
 *   bursts    16-line strided bursts, then a random jump  (fooled the learner)
 *   streams16 16 interleaved streams                      (bandwidth pressure)
 *   compute   ALU work and data-dependent branches, no memory traffic
 *   code      calls through 256 KiB of generated functions (L1I misses)
 *   mixed     stream + chase + gather in the same loop    (one setting must compromise)
 *
 * Scenarios (--scenario):
 *   steady      one phase for the whole run (--phase): the learner should reach
 *               the best fixed setting; measures how much of the headroom it gets
 *   alias       stream <-> chase every --period iterations; at the default period
 *               a phase lasts about one learner window, so the "current" and
 *               "candidate" windows keep landing on different phases
 *   flicker     stream <-> pollute every 200 iterations, far below a window: the
 *               learner only sees the average; the best fixed setting is a compromise
 *   drift       blocks of 1000 iterations, stridealt with a probability rising from
 *               0 to 1 over the run, else stream: the best setting moves slowly, no
 *               fixed answer is right for long
 *   storm       mostly compute, with a rare 5000-iteration stream storm every
 *               200000 iterations: almost every window is uninformative, and the
 *               storms decide the run time
 *   regime      30% stream, then 70% pollute: whatever was learned first becomes
 *               wrong; a learner that stopped exploring never recovers
 *   seesaw      stridealt and stream in long phases (~2 M instructions each): the
 *               learner should re-adapt at every switch
 *   pareto      random phases of random kinds, Pareto-distributed lengths (many
 *               short, a few very long): no period to latch onto
 *   noise       compute only, prefetching cannot matter: any change the learner
 *               accepts is a false positive
 *   bandwidth   streams16: aggressive prefetching saturates memory bandwidth
 *   codedata    code walk and stream in long alternating phases: instruction and
 *               data prefetchers matter at different times
 *   mixed       the mixed primitive throughout
 *
 * --miter sets the total loop iterations in millions (default 4; one iteration is
 * about 5-15 instructions, so ~20-60 M instructions). */
#include "pfb.h"
#include <math.h>
#include <string.h>

extern uint64_t (*const pfb_code_fn[])(uint64_t);
extern const int pfb_code_functions;

typedef struct lnode { struct lnode *next; uint64_t val; } lnode_t;

static struct {
    uint8_t *stream, *stride, *pollute_cold, *bursts, *ms;
    uint64_t *hot, *A;
    uint32_t *B;
    uint8_t *list;
    lnode_t *q;
    uint64_t s_pos, t_pos, g_pos, b_pos, ms_pos[16], c_pos, cold_ctr, cold_epoch, b_jump;
    int t_flip;
    long stream_lines, stride_lines, cold_slots, a_elems, b_elems, burst_lines, ms_lines, hot_lines, code_n;
    int cold_bits, b_bits, a_bits;
    uint64_t rng, x;
} M;

static void setup(void) {
    const long L = G.line;
    M.stream_lines = 16L << 20 >> 6;   /* 16 MiB */
    M.stride_lines = 16L << 20 >> 6;
    M.cold_slots = (8L << 20 >> 6) / 2;  /* 8 MiB of 2-line runs */
    M.burst_lines = 8L << 20 >> 6;
    M.ms_lines = (16L << 20 >> 6) / 16;  /* 16 streams of 1 MiB */
    M.hot_lines = G.l1 / 2;
    M.stream = pfb_alloc((size_t)M.stream_lines * L, "stream");
    M.stride = pfb_alloc((size_t)M.stride_lines * L, "stridealt");
    M.pollute_cold = pfb_alloc((size_t)M.cold_slots * 2 * L, "pollute_cold");
    M.bursts = pfb_alloc((size_t)M.burst_lines * L, "bursts");
    M.ms = pfb_alloc((size_t)M.ms_lines * 16 * L, "streams16");
    M.hot = pfb_alloc((size_t)M.hot_lines * L, "hot");
    M.a_elems = (8L << 20) / 8;
    M.b_elems = 1L << 20;
    M.A = pfb_alloc((size_t)M.a_elems * 8, "gather_A");
    M.B = pfb_alloc((size_t)M.b_elems * 4, "gather_B");
    uint64_t s = G.seed;
    for (long i = 0; i < M.a_elems; i++) M.A[i] = (uint64_t)i;
    for (long i = 0; i < M.b_elems; i++) M.B[i] = (uint32_t)(xs64(&s) % (uint64_t)M.a_elems);
    const long n = (8L << 20) / L;     /* 8 MiB list, one node per line */
    M.list = pfb_alloc((size_t)n * L, "list");
    uint32_t *p = malloc(sizeof(uint32_t) * (size_t)n);
    for (long i = 0; i < n; i++) p[i] = (uint32_t)i;
    for (long i = n - 1; i > 0; i--) { long j = (long)(xs64(&s) % (uint64_t)i); uint32_t t = p[i]; p[i] = p[j]; p[j] = t; }
    for (long i = 0; i < n; i++) {
        ((lnode_t *)(M.list + (size_t)p[i] * L))->next = (lnode_t *)(M.list + (size_t)p[(i + 1) % n] * L);
        ((lnode_t *)(M.list + (size_t)i * L))->val = (uint64_t)i;
    }
    M.q = (lnode_t *)(M.list + (size_t)p[0] * L);
    free(p);
    M.cold_bits = log2_ceil((uint64_t)M.cold_slots);
    M.b_bits = log2_ceil((uint64_t)(M.burst_lines / 16));
    const uintptr_t f0 = (uintptr_t)pfb_code_fn[0], fl = (uintptr_t)pfb_code_fn[pfb_code_functions - 1];
    M.code_n = (long)(256.0 * 1024 / ((double)(fl - f0) / (pfb_code_functions - 1)));
    if (M.code_n > pfb_code_functions) M.code_n = pfb_code_functions;
    M.rng = G.seed ^ 0x5eed;
    M.x = G.seed;
}

enum { STREAM, STRIDEALT, CHASE, GATHER, POLLUTE, BURSTS, STREAMS16, COMPUTE, CODE, MIXED, NPHASE };
static const char *const PHASE[NPHASE] = {"stream", "stridealt", "chase", "gather", "pollute",
                                          "bursts", "streams16", "compute", "code", "mixed"};

/* Run `n` iterations of phase `ph`. Each primitive's loop holds its own load PCs. */
static uint64_t run(int ph, long n) {
    const long L = G.line;
    uint64_t sum = 0;
    switch (ph) {
    case STREAM:
        for (long i = 0; i < n; i++) {
            sum += LD(M.stream + M.s_pos);
            M.s_pos += (uint64_t)L; if (M.s_pos >= (uint64_t)M.stream_lines * L) M.s_pos = 0;
        }
        break;
    case STRIDEALT:
        for (long i = 0; i < n; i++) {
            sum += LD(M.stride + M.t_pos);
            M.t_pos += (uint64_t)(M.t_flip ? 8 : 4) * L; M.t_flip ^= 1;
            if (M.t_pos >= (uint64_t)M.stride_lines * L) M.t_pos = 0;
        }
        break;
    case CHASE:
        for (long i = 0; i < n; i++) { sum += M.q->val; M.q = M.q->next; }
        break;
    case GATHER:
        for (long i = 0; i < n; i++) {
            sum += LD(&M.A[M.B[M.g_pos]]);
            if (++M.g_pos == (uint64_t)M.b_elems) M.g_pos = 0;
        }
        break;
    case POLLUTE: /* 4 hot reads, then a 2-line single-use cold run (pfbench pollute) */
        for (long i = 0; i < n; i++) {
            if (i % 5 < 4) {
                sum += LD(M.hot + (((uint64_t)i * 8) % ((uint64_t)M.hot_lines * 8)));
            } else {
                if (M.cold_ctr == (uint64_t)M.cold_slots) { M.cold_ctr = 0; M.cold_epoch++; }
                const uint64_t slot = perm_epoch(M.cold_ctr++, (uint64_t)M.cold_slots, M.cold_bits, G.seed, M.cold_epoch);
                const uint8_t *c = M.pollute_cold + slot * 2 * (uint64_t)L;
                sum += LD(c) + LD(c + L);
            }
        }
        break;
    case BURSTS: /* 16 strided lines (2-line stride), then jump to a random burst slot */
        for (long i = 0; i < n; i++) {
            sum += LD(M.bursts + M.b_pos);
            M.b_pos += 2 * (uint64_t)L;
            if ((i & 15) == 15) {
                M.b_jump++;
                M.b_pos = perm_n(M.b_jump % (uint64_t)(M.burst_lines / 32), (uint64_t)(M.burst_lines / 32), M.b_bits, G.seed) * 32 * (uint64_t)L;
            }
        }
        break;
    case STREAMS16:
        for (long i = 0; i < n; i++) {
            const int k = (int)(i & 15);
            sum += LD(M.ms + (uint64_t)k * M.ms_lines * L + M.ms_pos[k]);
            M.ms_pos[k] += (uint64_t)L; if (M.ms_pos[k] >= (uint64_t)M.ms_lines * L) M.ms_pos[k] = 0;
        }
        break;
    case COMPUTE: /* xorshift + a data-dependent branch: IPC varies, memory does not */
        for (long i = 0; i < n; i++) {
            uint64_t x = M.x;
            x ^= x << 13; x ^= x >> 7; x ^= x << 17;
            if (x & 1) sum += x * 3; else sum ^= x >> 5;
            M.x = x;
        }
        break;
    case CODE:
        for (long i = 0; i < n; i++) {
            M.x = pfb_code_fn[M.c_pos](M.x);
            if (++M.c_pos == (uint64_t)M.code_n) M.c_pos = 0;
        }
        sum += M.x;
        break;
    case MIXED:
        for (long i = 0; i < n; i++) {
            sum += LD(M.stream + M.s_pos) ^ M.q->val ^ LD(&M.A[M.B[M.g_pos]]);
            M.q = M.q->next;
            M.s_pos += (uint64_t)L; if (M.s_pos >= (uint64_t)M.stream_lines * L) M.s_pos = 0;
            if (++M.g_pos == (uint64_t)M.b_elems) M.g_pos = 0;
        }
        break;
    }
    return sum;
}

static double urand(void) { return (double)(xs64(&M.rng) >> 11) / 9007199254740992.0; }

int k_marathon(void) {
    const char *sc = cli_str("scenario", "alias", "steady | alias | flicker | drift | storm | regime | seesaw | pareto | noise | bandwidth | codedata | mixed");
    const char *phase = cli_str("phase", "stream", "steady: the phase to run");
    double miter = (double)cli_long("miter-x10", 40, "total iterations in units of 100K (default 40 = 4 M)") / 10.0;
    long period = cli_long("period", 2000, "alias: iterations per phase (about one 10K-instruction window)");
    cli_done();
    const long total = (long)(miter * 1e6);
    int steady_ph = -1;
    for (int i = 0; i < NPHASE; i++) if (!strcmp(phase, PHASE[i])) steady_ph = i;
    if (steady_ph < 0) die("--phase must be one of stream stridealt chase gather pollute bursts streams16 compute code mixed");
    setup();
    result_kv("scenario", "%s", sc); result_kv("iterations", "%ld", total);
    if (!strcmp(sc, "steady")) result_kv("phase", "%s", phase);
    if (!strcmp(sc, "alias")) result_kv("period", "%ld", period);

    /* Touch every phase once before the ROI so no phase starts cold inside it. */
    uint64_t sum = 0;
    for (int ph = 0; ph < NPHASE; ph++) sum += run(ph, 1000);

    long done = 0, switches = 0;
    pfb_roi_begin();
#define DO(ph, n) do { long n_ = (n); if (n_ > total - done) n_ = total - done; sum += run((ph), n_); done += n_; switches++; } while (0)
    if (!strcmp(sc, "steady")) {
        DO(steady_ph, total);
    } else if (!strcmp(sc, "alias")) {
        for (int k = 0; done < total; k ^= 1) DO(k ? CHASE : STREAM, period);
    } else if (!strcmp(sc, "flicker")) {
        for (int k = 0; done < total; k ^= 1) DO(k ? POLLUTE : STREAM, 200);
    } else if (!strcmp(sc, "drift")) {
        while (done < total) DO(urand() < (double)done / (double)total ? STRIDEALT : STREAM, 1000);
    } else if (!strcmp(sc, "storm")) {
        while (done < total) { DO(COMPUTE, 195000); DO(STREAM, 5000); }
    } else if (!strcmp(sc, "regime")) {
        DO(STREAM, (long)(0.3 * total)); DO(POLLUTE, total);
    } else if (!strcmp(sc, "seesaw")) {
        for (int k = 0; done < total; k ^= 1) DO(k ? STREAM : STRIDEALT, 250000);
    } else if (!strcmp(sc, "pareto")) {
        static const int kinds[] = {STREAM, STRIDEALT, CHASE, GATHER, POLLUTE, BURSTS, CODE};
        while (done < total) {
            const double len = 500.0 / pow(1.0 - urand(), 1.0 / 1.2);  /* Pareto, alpha 1.2, min 500 */
            DO(kinds[xs64(&M.rng) % 7], (long)(len < 400000 ? len : 400000));
        }
    } else if (!strcmp(sc, "noise")) {
        DO(COMPUTE, total);
    } else if (!strcmp(sc, "bandwidth")) {
        DO(STREAMS16, total);
    } else if (!strcmp(sc, "codedata")) {
        for (int k = 0; done < total; k ^= 1) DO(k ? STREAM : CODE, k ? 250000 : 60000);
    } else if (!strcmp(sc, "mixed")) {
        DO(MIXED, total / 2);
    } else {
        die("unknown --scenario %s", sc);
    }
#undef DO
    pfb_roi_end((uint64_t)done, sum);
    info("marathon %s: %ld iterations in %ld phases", sc, done, switches);
    return 0;
}
