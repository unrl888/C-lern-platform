#include <stdio.h>

int main(void)
{
    int a, b, c;
    scanf("%d %d %d", &a, &b, &c);

    int average = (a + b + c) / 3;
    printf("%d\n", average);
    return 0;
}
