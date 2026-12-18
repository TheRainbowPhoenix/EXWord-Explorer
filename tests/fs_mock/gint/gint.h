#ifndef MOCK_GINT_H
#define MOCK_GINT_H
typedef struct { int (*function)(void *); void *arg; } gint_call_t;
#define GINT_CALL(fn, arg) ((gint_call_t){(int (*)(void *))(fn), (arg)})
static inline int gint_call(gint_call_t c) { return c.function(c.arg); }
static inline int gint_world_switch(gint_call_t c) { return c.function(c.arg); }
#endif
