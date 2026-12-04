#include <stdio.h>

int digit_sum(int n);

#include "solution.c"

int main(void)
{
    int n;
    while (scanf("%d", &n) == 1) {
        printf("%d\n", digit_sum(n));
    }
    return 0;
}
