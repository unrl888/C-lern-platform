#include <stdio.h>

#define BIT(k) \
    if (started || (n >> (k)) % 2 == 1 || (k) == 0) { \
        printf("%d", (n >> (k)) % 2); \
        started = 1; \
    }

int main(void)
{
    int n;
    scanf("%d", &n);

    int started = 0;
    BIT(30) BIT(29) BIT(28) BIT(27) BIT(26) BIT(25) BIT(24) BIT(23) BIT(22) BIT(21)
    BIT(20) BIT(19) BIT(18) BIT(17) BIT(16) BIT(15) BIT(14) BIT(13) BIT(12) BIT(11)
    BIT(10) BIT(9) BIT(8) BIT(7) BIT(6) BIT(5) BIT(4) BIT(3) BIT(2) BIT(1) BIT(0)
    printf("\n");
    return 0;
}
