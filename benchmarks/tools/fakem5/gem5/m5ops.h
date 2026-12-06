/* Stand-in for gem5's m5ops: real (non-inlined) functions so a tracer can start at
 * m5_work_begin and stop at m5_work_end, i.e. trace exactly the kernel's ROI. */
#include <stdint.h>
__attribute__((noipa, used)) void m5_work_begin(uint64_t a, uint64_t b) { __asm__ volatile("" ::: "memory"); (void)a; (void)b; }
__attribute__((noipa, used)) void m5_work_end(uint64_t a, uint64_t b) { __asm__ volatile("" ::: "memory"); (void)a; (void)b; }
