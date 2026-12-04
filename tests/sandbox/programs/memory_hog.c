/* Allocates and touches argv[1] MiB ("inf": without bound), then exits normally. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "ok") == 0) {
        puts("ok");
        return 0;
    }
    int unbounded = argc > 1 && strcmp(argv[1], "inf") == 0;
    long wanted = argc > 1 && !unbounded ? atol(argv[1]) : 0;
    long got = 0;
    while (unbounded || got < wanted) {
        char *block = malloc(1 << 20);
        if (block == NULL) {
            break;
        }
        memset(block, 1, 1 << 20);
        got++;
    }
    printf("allocated %ld MiB\n", got);
    return 0;
}
