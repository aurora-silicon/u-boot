/* SPDX-License-Identifier: MIT */
#ifndef _SPMI_SPMI_APPLE_H
#define _SPMI_SPMI_APPLE_H

#include <linux/types.h>

struct udevice;

/*
 * The SPMI commands a port controller on an Apple SPMI bus takes besides the
 * uclass's byte registers. @bus is the UCLASS_SPMI device, @sid the slave.
 * Each returns 0 or a negative errno.
 */
int apple_spmi_wakeup(struct udevice *bus, u8 sid);
/* The register 0 write command: @value is at most 0x7f */
int apple_spmi_zero_write(struct udevice *bus, u8 sid, u8 value);
/* 1 to 16 bytes from or to the 8-bit register address @reg */
int apple_spmi_ext_read(struct udevice *bus, u8 sid, u8 reg, u8 *buf, size_t len);
int apple_spmi_ext_write(struct udevice *bus, u8 sid, u8 reg, const u8 *buf,
			 size_t len);

#endif
