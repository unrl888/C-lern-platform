/* Does argv[1] iterations of deterministic work. */
#include <stdio.h>
#include <stdlib.h>

int main(int argc, char **argv) {
    long iterations = argc > 1 ? atol(argv[1]) : 1000;
    unsigned long state = 12345;
    for (long i = 0; i < iterations; i++) {
        state = state * 6364136223846793005UL + 1442695040888963407UL;
    }
    printf("%lu\n", state % 1000);
    return 0;
}
