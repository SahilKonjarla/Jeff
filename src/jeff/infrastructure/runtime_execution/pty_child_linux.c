/* Child-only Linux handoff. A future interactive guard must own the exact
 * slave, verify admission and Docker policy, and fork before calling this.
 * No daemon, parent loop, entrypoint, or production guard includes this file.
 */
#include "pty_child_policy.h"

#if defined(__aarch64__)
#define G_NR_setsid 157
#elif defined(__x86_64__)
#define G_NR_setsid 112
#endif

__attribute__((used,section(".jeff.pty.child")))
static const unsigned char jpt_child_abi[] = {'J','P','C','1'};

static const char *const jpt_argv[] = {
    "/usr/local/bin/python", "-I", "-B", "/opt/jeff/pty_fixture.py", 0
};
static const char *const jpt_environment[] = {
    "PATH=/usr/bin:/bin", "HOME=/nonexistent", "LC_ALL=C", 0
};

__attribute__((noreturn)) static void jpt_child_failure(void) {
    G_CALL(exit_group,126,0,0,0,0,0);
    __builtin_trap();
}

static void jpt_restore_signals(void) {
    static const int signals[] = {1,2,3,13,15,17};
    const struct g_action defaults = {0,0,0,0};
    const g_u64 empty = 0;
    for (unsigned i = 0; i < sizeof(signals)/sizeof(signals[0]); ++i) {
        if (G_CALL(rt_sigaction,signals[i],&defaults,0,8,0,0) < 0)
            jpt_child_failure();
    }
    if (G_CALL(rt_sigprocmask,2,&empty,0,8,0,0) < 0)
        jpt_child_failure();
}

__attribute__((noreturn)) void jpt_child_enter(int slave) {
    if (slave < 3 || G_CALL(setsid,0,0,0,0,0,0) < 0)
        jpt_child_failure();
    for (int target = 0; target < 3; ++target) {
        if (G_CALL(dup3,slave,target,0,0,0,0) != target)
            jpt_child_failure();
    }
    if (G_CALL(close_range,3,0xffffffffU,0,0,0,0) < 0)
        jpt_child_failure();
    jpt_restore_signals();
    const struct g_program inherited = {
        (g_u16)(sizeof(g_child_policy)/sizeof(g_child_policy[0])),g_child_policy
    };
    const struct g_program terminal = {
        (g_u16)(sizeof(jpt_child_policy)/sizeof(jpt_child_policy[0])),jpt_child_policy
    };
    if (G_CALL(prctl,38,1,0,0,0,0) < 0 ||
        G_CALL(seccomp,1,0,&inherited,0,0,0) < 0 ||
        G_CALL(seccomp,1,0,&terminal,0,0,0) < 0)
        jpt_child_failure();
    G_CALL(execve,jpt_argv[0],jpt_argv,jpt_environment,0,0,0);
    jpt_child_failure();
}
