/* k_mixload: one loop, two loads that want different prefetchers.
 *   chase: p = p->next over a 2 MiB randomly linked list, walked many times
 *          (a correlation/markov prefetcher learns it; a stride prefetcher cannot)
 *   stream: a[i] read once, front to back, over 12 MiB (stride wins; markov cannot,
 *           every address is new)
 * One global hint must pick one engine; per-instruction hints can use both. */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <gem5/m5ops.h>

#define NODES 32768
#define PASSES 10
#define STEP 4            /* int64 elements per iteration: 32 B, two per line */
typedef struct node { struct node *next; uint64_t val; char pad[48]; } node_t;
static node_t nodes[NODES];
static uint64_t a[(uint64_t)NODES * PASSES * STEP];

int main(void)
{
    uint32_t perm[NODES], x = 12345;
    for (uint32_t i = 0; i < NODES; i++) perm[i] = i;
    for (uint32_t i = NODES - 1; i > 0; i--) {
        x ^= x << 13; x ^= x >> 17; x ^= x << 5;
        uint32_t j = x % (i + 1), t = perm[i]; perm[i] = perm[j]; perm[j] = t;
    }
    for (uint32_t i = 0; i < NODES; i++) {
        nodes[perm[i]].next = &nodes[perm[(i + 1) % NODES]];
        nodes[perm[i]].val = i;
    }
    for (uint64_t i = 0; i < sizeof a / sizeof a[0]; i++) a[i] = i * 7;

    m5_work_begin(0, 0);
    node_t *p = &nodes[perm[0]];
    uint64_t sum = 0, n = (uint64_t)NODES * PASSES;
    for (uint64_t i = 0; i < n; i++) {
        p = p->next;
        sum += p->val ^ a[i * STEP];
    }
    m5_work_end(0, 0);
    printf("%llu\n", (unsigned long long)sum);
    return 0;
}
