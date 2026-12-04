/* Every level includes the file twice: about 2^200 inclusions, endless diagnostics,
 * little memory. Only the build timeout stops it. */
#include __FILE__
#include __FILE__

int main(void) {
    return 0;
}
