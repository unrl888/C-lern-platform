#include <stdio.h>

int main(void)
{
    int a, b, c;
    scanf("%d %d %d", &a, &b, &c);

    double average = (a + b + c) / 3.0;
    printf("%.6f\n", average);
    return 0;
}
