/* Sums the integers on stdin: used to check that tests run independently. */
#include <stdio.h>

int main(void) {
    long sum = 0, value;
    while (scanf("%ld", &value) == 1) {
        sum += value;
    }
    printf("%ld\n", sum);
    return 0;
}
