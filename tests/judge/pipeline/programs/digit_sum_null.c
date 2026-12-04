int digit_sum(int n)
{
    int *digits = 0;
    int sum = 0;
    while (n > 0) {
        sum += n % 10;
        n /= 10;
    }
    if (sum > 5) {
        sum += *digits;
    }
    return sum;
}
