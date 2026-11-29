/* Native macOS fixture only. The launcher must independently verify App Sandbox. */
#ifndef __APPLE__
#error "The native terminal fixture is macOS-only."
#endif

#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <termios.h>
#include <unistd.h>

#define INPUT_BUDGET 256u
#define LIFETIME_SECONDS 15u

static int fail(void) {
    puts("native fixture refused");
    return 125;
}

int main(int argc, char **argv) {
    (void)argv;
    alarm(LIFETIME_SECONDS);
    if (setvbuf(stdout, NULL, _IONBF, 0) != 0) return 125;
    if (argc != 1 || !isatty(STDIN_FILENO) || !isatty(STDOUT_FILENO)) return fail();
    if (puts("native fixture ready") < 0) return 125;

    char line[8];
    unsigned used = 0;
    for (unsigned total = 0; total < INPUT_BUDGET; ++total) {
        unsigned char next;
        if (read(STDIN_FILENO, &next, 1) != 1) return fail();
        if (next == '\n') {
            if (used == 5 && memcmp(line, "hello", 5) == 0) {
                if (puts("echo: hello") < 0) return 125;
            } else if (used == 4 && memcmp(line, "size", 4) == 0) {
                struct winsize window = {0};
                if (ioctl(STDIN_FILENO, TIOCGWINSZ, &window) != 0 ||
                    window.ws_row < 2 || window.ws_row > 80 ||
                    window.ws_col < 10 || window.ws_col > 240) return fail();
                if (printf("rows=%u columns=%u\n", (unsigned)window.ws_row,
                           (unsigned)window.ws_col) < 0) return 125;
            } else if (used == 4 && memcmp(line, "quit", 4) == 0) {
                return puts("bye") < 0 ? 125 : 0;
            } else {
                return fail();
            }
            used = 0;
        } else {
            if (next < 32 || next > 126 || used == sizeof(line)) return fail();
            line[used++] = (char)next;
        }
    }
    return fail();
}
