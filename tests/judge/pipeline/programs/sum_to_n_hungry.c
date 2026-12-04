#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(void)
{
    int n;
    scanf("%d", &n);

    /* 40 MB, touched: fine for the debug phase, over a 16 MB release limit */
    size_t size = 40u * 1024 * 1024;
    char *scratch = malloc(size);
    memset(scratch, 1, size);

    int sum = 0;
    for (int i = 1; i <= n; i++) {
        sum += i + scratch[i] - 1;
    }
    free(scratch);

    printf("%d\n", sum);
    return 0;
}
