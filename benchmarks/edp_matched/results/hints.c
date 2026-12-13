struct region {int (*function)(void); unsigned int cap,fill;};
extern int k_stream(void);
extern int k_gather(void);
extern int k_phase(void);
const struct region hints[] __attribute__((used,section(".edp_hint"),aligned(8))) = {
  {k_stream, 16, 50},
  {k_gather, 4, 100},
  {k_phase, 16, 50},
};
