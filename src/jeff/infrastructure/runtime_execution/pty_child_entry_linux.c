/* Disposable ARM64 guest candidate trampoline. Not a production entrypoint. */
#include "guard_abi.h"

#if !defined(__aarch64__)
#error The first interactive guest candidate is Linux ARM64 only
#endif

__attribute__((noreturn)) void jpt_child_enter(int slave);

static __attribute__((noreturn)) void reject(void) {
    G_CALL(exit_group,126,0,0,0,0,0);
    __builtin_trap();
}

__attribute__((used,noreturn)) void jpt_trampoline(g_u64 *stack) {
    if (stack[0] != 2)
        reject();
    const char *arg = (const char *)stack[2];
    unsigned fd = 0, length = 0;
    while (*arg) {
        if (++length > 4 || *arg < '0' || *arg > '9')
            reject();
        fd = fd*10U + (unsigned)(*arg++ - '0');
    }
    g_u32 real, effective, saved;
    if (fd < 3 || fd > 1023 ||
        G_CALL(getresuid,&real,&effective,&saved,0,0,0) < 0 ||
        !real || real != effective || real != saved)
        reject();
    /* EBADF/EINVAL are refused before any stdio descriptor is changed. */
    if (G_CALL(fcntl,fd,1,0,0,0,0) < 0)
        reject();
    jpt_child_enter((int)fd);
}

__attribute__((naked,noreturn)) void _start(void) {
    __asm__ volatile("mov x0, sp\nbl jpt_trampoline\nbrk #0");
}
