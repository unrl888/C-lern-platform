/* Integer division by zero traps (SIGFPE) on x86-64 but yields 0 on AArch64. */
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
    volatile int zero = 0;
    printf("%d\n", 1 / zero);
    return 0;
}
