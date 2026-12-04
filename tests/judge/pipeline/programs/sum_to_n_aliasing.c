#include <stdio.h>

/* Breaks strict aliasing: at -O0 the float store overwrites the int and this returns 0,
 * at -O2 gcc assumes the two pointers do not alias and returns 1. No sanitizer sees it. */
static int stored(int *a, float *b)
{
    *a = 1;
    *b = 0.0f;
    return *a;
}

int main(void)
{
    int n;
    scanf("%d", &n);

    int sum = 0;
    for (int i = 1; i <= n; i++) {
        sum += i;
    }

    int x = 5;
    printf("%d\n", sum + stored(&x, (float *)&x));
    return 0;
}
