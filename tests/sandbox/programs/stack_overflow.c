#include <stdio.h>
#include <string.h>

static int deeper(int depth) {
    volatile char frame[256];
    frame[0] = (char)depth;
    return deeper(depth + 1) + frame[0]; /* not a tail call */
}

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    return deeper(0);
}
