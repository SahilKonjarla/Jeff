/* Additive seccomp policy for the fixed interactive fixture. This does not
 * replace Docker confinement or the original inherited workload filter.
 * No production guard includes this source until kernel qualification.
 */
#ifndef JEFF_PTY_CHILD_POLICY_H
#define JEFF_PTY_CHILD_POLICY_H

#include "guard_abi.h"

#if defined(__aarch64__)
#define JPT_NR_IOCTL 29
#elif defined(__x86_64__)
#define JPT_NR_IOCTL 16
#else
#error Unsupported Linux PTY syscall ABI
#endif

#define JPT_TIOCGWINSZ 0x5413U
#define JPT_REQUIRE_WORD(offset, expected) \
    G_STMT(0x20,offset), G_JUMP(0x15,expected,1,0), G_STMT(0x06,0x50019)

__attribute__((used,section(".jeff.pty.policy")))
static const struct g_filter jpt_child_policy[] = {
    G_STMT(0x20,4), G_JUMP(0x15,G_AUDIT,1,0), G_STMT(0x06,0x80000000),
    G_STMT(0x20,0), G_JUMP(0x45,0x40000000U,0,1), G_STMT(0x06,0x80000000),
    G_JUMP(0x15,JPT_NR_IOCTL,1,0), G_STMT(0x06,0x7fff0000),
    /* Require both words of fd==0 and request==TIOCGWINSZ. Other ioctl
     * calls are still denied, with ENOTTY for userspace compatibility.
     * fd 0 is the slave at exec; seccomp selects numbers, not file identity.
     */
    JPT_REQUIRE_WORD(16,0), JPT_REQUIRE_WORD(20,0),
    JPT_REQUIRE_WORD(24,JPT_TIOCGWINSZ), JPT_REQUIRE_WORD(28,0),
    G_STMT(0x06,0x7fff0000)
};

#undef JPT_REQUIRE_WORD
#undef JPT_TIOCGWINSZ
#undef JPT_NR_IOCTL
#endif
