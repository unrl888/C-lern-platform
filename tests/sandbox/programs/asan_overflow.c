#include <stdio.h>
#include <stdlib.h>

int main(int argc, char **argv) {
    (void)argv;
    int *values = malloc(4 * sizeof *values);
    values[3 + argc] = 1; /* one past the end with no arguments */
    printf("%d\n", values[0]);
    free(values);
    return 0;
}
