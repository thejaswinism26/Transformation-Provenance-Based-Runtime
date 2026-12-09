/* The Review 1 regions (regions/kernel.c, stencil.c, guarded.c) and the Review 1
 * driver (driver.c), compiled as ONE translation unit so the v2 pipeline
 * (plugin + probes + attribution + selective rollback) runs on the original demo too.
 * usage: ./prog <n> <reps> [mode]   (see driver.c) */
#include "../../regions/kernel.c"
#include "../../regions/stencil.c"
#include "../../regions/guarded.c"
#include "../../driver.c"
