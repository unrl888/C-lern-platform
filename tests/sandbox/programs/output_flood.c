/* Writes forever to stdout (or to stderr with argument "stderr"). */
#include <stdio.h>
#include <string.h>

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    FILE *out = argc > 1 && strcmp(argv[1], "stderr") == 0 ? stderr : stdout;
    for (;;) {
        fputs("all work and no play makes jack a dull boy\n", out);
    }
}
