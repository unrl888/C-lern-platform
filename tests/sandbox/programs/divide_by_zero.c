/* Integer division by zero traps (SIGFPE) on x86-64 but yields 0 on AArch64.
 *
 * Both operands are volatile so that a real division is emitted: with a constant
 * numerator of 1 gcc -O2 replaces the division with a comparison and nothing traps. */
#include <stdio.h>
#include <string.h>

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
#if defined(__x86_64__) || defined(__i386__)
    fputs("arch x86\n", stderr);
#elif defined(__aarch64__)
    fputs("arch aarch64\n", stderr);
#else
    fputs("arch other\n", stderr);
#endif
    volatile int seven = 7;
    volatile int zero = 0;
    printf("%d\n", seven / zero);
    return 0;
}
