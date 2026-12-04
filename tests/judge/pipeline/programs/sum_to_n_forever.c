#include <stdio.h>

int main(void)
{
    int n;
    scanf("%d", &n);

    long long sum = 0;
    for (;;) {
        sum += n;
    }
    printf("%lld\n", sum);
    return 0;
}
