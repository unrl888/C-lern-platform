/* A 1 GiB initialised array: the assembler would have to write all of it. */
char big[1u << 30] = {1};

int main(void) {
    return big[0];
}
