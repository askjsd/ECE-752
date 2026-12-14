/* Emit the Pfbench demand-load stream in a controlled five-instruction loop.
 * The kernel addresses come from real LD calls. PCs, registers and branches
 * describe the synthetic loop, not the compiler's machine instructions.
 */
#define _GNU_SOURCE
#include "pfb.h"
#include <string.h>

struct record {
    uint64_t ip;
    uint8_t branch, taken, dst[2], src[4];
    uint64_t stores[2], loads[4];
};
_Static_assert(sizeof(struct record) == 64, "ChampSim input format");

static FILE *out;
static int recording;
static size_t issued;
static uintptr_t bases[3];
static size_t sizes[3];

static void *capture_alloc(size_t bytes, const char *name) {
    int slot = !strcmp(name,"region") ? 0 : !strcmp(name,"hot") ? 1 : 2;
    void *buffer = pfb_alloc(bytes, name);
    bases[slot] = (uintptr_t)buffer;
    sizes[slot] = bytes;
    return buffer;
}

static uint64_t capture_load(const void *pointer) {
    if (recording) {
        uintptr_t address = (uintptr_t)pointer;
        int slot = 0;
        while (slot < 3 && (address < bases[slot] || address - bases[slot] >= sizes[slot]))
            ++slot;
        if (slot == 3) die("unmapped load");
        uint64_t pc = slot == 0 ? 0x410000 : slot == 1 ? 0x420000 : 0x420040;
        uint64_t physical_offset = address - bases[slot];
        uint64_t data = 0x10000000ULL + slot * 0x200000ULL + physical_offset;
        struct record body[] = {
            {.ip=pc, .dst={1}, .src={3}, .loads={data}},
            {.ip=pc+4,  .dst={2},  .src={1,2}},
            {.ip=pc+8,  .dst={3},  .src={3}},
            {.ip=pc+12, .dst={25}, .src={3}},
            {.ip=pc+16, .branch=1, .taken=1, .dst={26}, .src={25,26}}
        };
        if (fwrite(body, sizeof(struct record), 5, out) != 5) die("trace write failed");
        ++issued;
    }
    return *(const volatile uint64_t *)pointer;
}

static void begin_capture(void) {
    issued = 0;
    recording = 1;
}

static void end_capture(uint64_t count, uint64_t checksum) {
    if (issued != count) die("load count mismatch");
    recording = 0;
    pfb_sink = checksum;
}

#undef LD
#define LD(p) capture_load(p)
#define pfb_alloc capture_alloc
#define pfb_roi_begin begin_capture
#define pfb_roi_end end_capture
#include "k_stride.c"
#include "k_mix.c"

static void bursts(int short_region) {
    char *args[] = {"bursts",short_region ? "--accesses=80000" : "--accesses=248000",
                    "--region-lines=8192","--burst-lines=8","--jumps=1"};
    G.kernel = args[0];
    cli_init(5, args);
    k_bursts();
}

static void pollute(int short_region) {
    char *args[] = {"pollute",short_region ? "--hot-accesses=53336" : "--hot-accesses=168000",
                    "--hot-lines=384","--cold-lines=16384","--cold-every=4","--cold-run-lines=2"};
    G.kernel = args[0];
    cli_init(6, args);
    k_pollute();
}

int main(int argc, char **argv) {
    if (argc != 4) die("usage: access_trace bursts|pollute|aba seed output");
    G = (pfb_cfg){.line=64,.l1=512,.l2=4096,.l3=16384,.big=8192,
                  .seed=strtoull(argv[2],NULL,10),.quiet=1};
    if (!G.seed) die("seed must be positive");
    out = fopen(argv[3], "wb");
    if (!out) die("cannot create output");
    if (!strcmp(argv[1],"bursts")) bursts(0);
    else if (!strcmp(argv[1],"pollute")) pollute(0);
    else if (!strcmp(argv[1],"aba")) {
        bursts(1);
        pollute(1);
        bursts(0);
    } else die("unknown case");
    if (fclose(out)) die("trace flush failed");
    return 0;
}
