#include <stdio.h>

int main(void)
{
    int n;
    scanf("%d", &n);

    int high = 1;
    while (high <= n / 2) {
        high *= 2;
    }
    while (high > 0) {
        printf("%d", n / high % 2);
        high /= 2;
    }
    printf("\n");
    return 0;
}
