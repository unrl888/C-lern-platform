#include <stdio.h>
#include <stdlib.h>

int main(void)
{
    int n;
    scanf("%d", &n);

    int *numbers = malloc(n * sizeof *numbers);
    int sum = 0;
    int max = 0;
    for (int i = 0; i < n; i++) {
        scanf("%d", &numbers[i]);
        sum += numbers[i];
        if (i == 0 || numbers[i] > max) {
            max = numbers[i];
        }
    }

    printf("%d %d\n", sum, max);
    return 0; /* numbers is never freed */
}
