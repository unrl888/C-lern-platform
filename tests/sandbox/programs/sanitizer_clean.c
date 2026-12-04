#include <stdio.h>
#include <stdlib.h>

int main(void) {
    int count = 1000;
    long *values = malloc((size_t)count * sizeof *values);
    long sum = 0;
    for (int i = 0; i < count; i++) {
        values[i] = (long)i * i;
        sum += values[i];
    }
    free(values);
    printf("%ld\n", sum);
    return 0;
}
