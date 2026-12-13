/* A made-up program that mixes calculating with waiting for memory, to test
 * clock hints. Each round does whole-number maths, decimal maths, then one
 * kind of waiting:
 *
 *   -DCHASE=n   follow n links of a scattered 2 MB list each round
 *   -DLOOKUP=n  do n reads of the form big[idx[i]] from a 4 MB table
 */
#include <stdint.h>
#include <stdio.h>
#ifndef CHASE
#define CHASE 0
#endif
#ifndef LOOKUP
#define LOOKUP 0
#endif
#define NODES 32768
#define BIG (1 << 20)
#define IDX 8192
#define FM 48
typedef struct node
{
    struct node *next;
    uint64_t val;
    char pad[48];
} node_t;
static node_t nodes[NODES];
uint32_t big[BIG]; /* not static, or the compiler sees it is all zeros and
                      drops the reads */
static uint32_t idx[IDX];
static float a[FM][FM], b[FM][FM], c[FM][FM];

__attribute__((noinline)) static uint32_t
whole(uint32_t x)
{
    for (int i = 0; i < 60000; i++) {
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        x += (uint32_t)i;
    }
    return x;
}
__attribute__((noinline)) static void
decimal(void)
{
    for (int k = 0; k < FM; k++) {
        for (int i = 0; i < FM; i++) {
            for (int j = 0; j < FM; j++) {
                c[i][j] += a[i][k] * b[k][j];
            }
        }
    }
}
__attribute__((noinline)) static uint64_t
chase(node_t **at, int n)
{
    node_t *p = *at;
    uint64_t sum = 0;
    for (int i = 0; i < n; i++) {
        sum += p->val;
        p = p->next;
    }
    *at = p;
    return sum;
}
__attribute__((noinline)) static uint64_t
lookup(int n)
{
    uint64_t sum = 0;
    for (int i = 0; i < n; i++) {
        sum += big[idx[i & (IDX - 1)]];
    }
    return sum;
}
int
main(void)
{
    /* An odd multiplier modulo a power of two visits every node once, far
     * apart each time. */
    for (uint32_t i = 0, at = 0; i < NODES; i++) {
        uint32_t to = (at * 20077u + 12345u) & (NODES - 1);
        nodes[at].next = &nodes[to];
        nodes[at].val = i;
        at = to;
    }
    uint32_t r = 752;
    for (int i = 0; i < IDX; i++) {
        r ^= r << 13;
        r ^= r >> 17;
        r ^= r << 5;
        idx[i] = r & (BIG - 1);
    }
    for (int i = 0; i < FM; i++) {
        for (int j = 0; j < FM; j++) {
            a[i][j] = (float)(i + j);
            b[i][j] = (float)(i - j);
        }
    }
    node_t *p = nodes;
    uint64_t sum = 0;
    for (int round = 0; round < 4; round++) {
        r = whole(r);
        decimal();
        if (CHASE) {
            sum += chase(&p, CHASE);
        }
        if (LOOKUP) {
            sum += lookup(LOOKUP);
        }
    }
    printf("%llu %u %f\n", (unsigned long long)sum, r, (double)c[7][9]);
    return 0;
}
