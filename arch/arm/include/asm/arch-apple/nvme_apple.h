/* SPDX-License-Identifier: GPL-2.0+ */
#ifndef __ASM_ARCH_APPLE_NVME_APPLE_H
#define __ASM_ARCH_APPLE_NVME_APPLE_H

#include <stdbool.h>

/* Reserve, in the OS devicetree, RTKit buffers of an ANS session handed on live. */
#if IS_ENABLED(CONFIG_NVME_APPLE)
int apple_nvme_fdt_fixup(void *blob);
bool apple_nvme_has_post_m4(void);
#else
static inline int apple_nvme_fdt_fixup(void *blob) { return 0; }
static inline bool apple_nvme_has_post_m4(void) { return false; }
#endif

#endif
