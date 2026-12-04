#include <stdio.h>

int main(void)
{
    int n;
    scanf("%d", &n);

    int sum = 0;
    int max = 0; /* wrong for negative numbers */
    for (int i = 0; i < n; i++) {
        int x;
        scanf("%d", &x);
        sum += x;
        if (x > max) {
            max = x;
        }
    }

    printf("%d %d\n", sum, max);
    return 0;
}
