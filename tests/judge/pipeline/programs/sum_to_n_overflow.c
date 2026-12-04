#include <stdio.h>

int main(void)
{
    int n;
    scanf("%d", &n);

    /* n * (n + 1) / 2, scaled to avoid "rounding": overflows int for n = 10000 */
    int sum = n * (n + 1) * 1000 / 2000;

    printf("%d\n", sum);
    return 0;
}
