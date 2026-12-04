#include <stdio.h>

int main(void)
{
    int n;
    scanf("%d", &n);

    int numbers[1000];
    for (int i = 0; i < n; i++) {
        scanf("%d", &numbers[i]);
    }

    int sum = 0;
    int max = numbers[0];
    for (int i = 0; i < n; i++) {
        sum += numbers[i];
        if (numbers[i] > max) {
            max = numbers[i];
        }
    }

    printf("%d %d\n", sum, max);
    return 0;
}
