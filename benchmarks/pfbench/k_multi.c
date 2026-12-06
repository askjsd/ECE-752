/* Loops whose loads want different prefetchers.
 *
 * Every other pfbench kernel puts its pattern on one load instruction, so one
 * prefetcher setting is always enough. Real loops mix patterns. These kernels give
 * each load its own pattern, so one global (or one per-loop) setting must compromise,
 * while per-instruction settings need not.
 *
 *   mixload  pointer chase + sequential stream in the same loop. The chase follows a
 *            random list that is walked twice (the first walk trains a correlation /
 *            Markov prefetcher; cover it with the simulator's warm-up). The stream
 *            reads one new line per hop and is never reused, so only a stride or
 *            next-line prefetcher helps it, and its misses are new addresses that a
 *            Markov prefetcher can never learn.
 *
 *   spmv     sparse matrix x dense vector in CSR form, sum += val[j] * x[col[j]].
 *            val[] and col[] are streams; x[col[j]] is a random gather. The ROI
 *            repeats the product (--reps, default 2), so the gather's address
 *            sequence repeats and a Markov prefetcher can learn it from the first
 *            repetition, while a stride prefetcher handles the streams. */
#include "pfb.h"

typedef struct mnode { struct mnode *next; uint64_t val; } mnode_t;

int k_mixload(void) {
    long n     = cli_long("nodes", big_lines(), "list nodes, one per line (default --big-lines)");
    long walks = cli_long("walks", 2, "list traversals in the ROI (the first trains a Markov prefetcher)");
    long every = cli_long("stream-every", 1, "hops per new stream line (1 = one stream line per hop)");
    cli_done();
    if (n < 2 || walks < 1 || every < 1) die("--nodes >= 2, --walks >= 1, --stream-every >= 1");
    const long steps = n * walks;
    const long slines = steps / every + 1;
    uint8_t *mem = pfb_alloc((size_t)n * G.line, "list");
    uint8_t *sb = pfb_alloc((size_t)slines * G.line, "stream");
#define NODE(i) ((mnode_t *)(mem + (size_t)(i) * G.line))
    uint64_t s = G.seed;
    uint32_t *p = malloc(sizeof(uint32_t) * n);
    for (long i = 0; i < n; i++) p[i] = (uint32_t)i;
    for (long i = n - 1; i > 0; i--) {                  /* Sattolo: one random cycle */
        long j = (long)(xs64(&s) % (uint64_t)i);
        uint32_t t = p[i]; p[i] = p[j]; p[j] = t;
    }
    for (long i = 0; i < n; i++) { NODE(p[i])->next = NODE(p[(i + 1) % n]); NODE(i)->val = (uint64_t)i; }
    mnode_t *q = NODE(p[0]);
#undef NODE
    free(p);
    result_kv("nodes", "%ld", n); result_kv("walks", "%ld", walks); result_kv("stream_every", "%ld", every);

    /* the stream advances one element per hop; `every` hops share one line */
    const long step = G.line / every;
    uint64_t sum = 0;
    pfb_roi_begin();
    for (long i = 0; i < steps; i++) {
        sum += q->val ^ LD(sb + (uint64_t)i * step);    /* stream load: its own PC */
        q = q->next;                                    /* chase load: its own PC  */
    }
    pfb_roi_end((uint64_t)steps, sum);
    return 0;
}

int k_spmv(void) {
    long xl   = cli_long("x-lines", big_lines(), "size of the dense vector x in lines (default --big-lines)");
    long rows = cli_long("rows", 8192, "matrix rows");
    long nzr  = cli_long("nnz-per-row", 8, "non-zeros per row");
    long reps = cli_long("reps", 2, "products in the ROI (the first trains a Markov prefetcher)");
    cli_done();
    if (xl < 1 || rows < 1 || nzr < 1 || reps < 1) die("--x-lines, --rows, --nnz-per-row, --reps must be >= 1");
    const long xn = xl * (G.line / 8), nnz = rows * nzr;
    if (xn > 0xFFFFFFFFL) die("--x-lines too large for 32-bit column indices");
    uint64_t *x = pfb_alloc((size_t)xl * G.line, "x");
    uint64_t *val = pfb_alloc(sizeof(uint64_t) * (size_t)nnz, "val");
    uint32_t *col = pfb_alloc(sizeof(uint32_t) * (size_t)nnz, "col");
    uint32_t *rowptr = pfb_alloc(sizeof(uint32_t) * (size_t)(rows + 1), "rowptr");
    uint64_t s = G.seed;
    for (long i = 0; i < xn; i++) x[i] = (uint64_t)i;
    for (long r = 0; r <= rows; r++) rowptr[r] = (uint32_t)(r * nzr);
    for (long j = 0; j < nnz; j++) { val[j] = (uint64_t)j | 1; col[j] = (uint32_t)(xs64(&s) % (uint64_t)xn); }
    result_kv("x_lines", "%ld", xl); result_kv("rows", "%ld", rows);
    result_kv("nnz_per_row", "%ld", nzr); result_kv("reps", "%ld", reps);

    uint64_t sum = 0;
    pfb_roi_begin();
    for (long k = 0; k < reps; k++)
        for (long r = 0; r < rows; r++) {
            const uint32_t end = LD32(&rowptr[r + 1]);
            for (uint32_t j = LD32(&rowptr[r]); j < end; j++)
                sum += LD(&val[j]) * LD(&x[LD32(&col[j])]);
        }
    pfb_roi_end((uint64_t)(reps * nnz), sum);
    return 0;
}
