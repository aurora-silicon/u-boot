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

/*
 * A DART with apple,retain-translation keeps the tables iBoot left. Identity-map
 * one uncached range for stream @sid through an entry of its four-level root
 * that is still empty, and touch nothing else. @tables is the zone the two new
 * table pages are built in, and must stay intact for as long as the DART may
 * walk them. -EBUSY: the entry is in use.
 */
#define APPLE_DART_RETAINED_TABLES	0x8000
int apple_dart_retained_map(struct udevice *dev, u32 sid, phys_addr_t paddr,
			    size_t size, void *tables);
void apple_dart_retained_unmap(struct udevice *dev, u32 sid, phys_addr_t paddr,
			       void *tables);

#endif
