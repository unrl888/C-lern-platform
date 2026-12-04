#include <limits.h>
#include <stdio.h>

int main(int argc, char **argv) {
    (void)argv;
    int value = INT_MAX;
    value += argc; /* signed overflow */
    printf("%d\n", value);
    return 0;
}
