/* SPDX-License-Identifier: GPL-2.0+ */

#ifndef __ASM_ARCH_APPLE_DART_H
#define __ASM_ARCH_APPLE_DART_H

#include <linux/types.h>

struct udevice;

/*
 * Keep a bypass-mode DART in bypass when it is removed for the OS handoff,
 * so a coprocessor left running can still reach its buffers.  Fails unless
 * the DART is active and in bypass.
 */
int apple_dart_retain_bypass(struct udevice *dev);

/*
 * Keep an active DART (bypass or 4-level translated) intact across OS handoff.
 */
int apple_dart_retain_session(struct udevice *dev);
void apple_dart_release_bypass(struct udevice *dev);
bool apple_dart_is_bypass(struct udevice *dev);
int apple_dart_map_identity(struct udevice *dev, phys_addr_t paddr, size_t size);
int apple_dart_get_pt_pages(struct udevice *dev, phys_addr_t *pages, int max_pages);

#endif
