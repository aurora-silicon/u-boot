# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host ASan/UBSan tests for drivers/mailbox/apple-mbox.c."""
from pathlib import Path
import platform
import subprocess


def _build_and_run(tmp_path, name, test_main, extra_cflags=()):
    repo = Path(__file__).resolve().parents[3]
    src = (repo / 'drivers/mailbox/apple-mbox.c').read_text()
    start = src.index('#define REG_A2I_STAT')
    end = src.index('static const struct udevice_id apple_mbox_of_match[]')
    production = src[start:end]

    harness = r'''
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint32_t u32;
typedef uint64_t u64;
typedef uint64_t fdt_size_t;

#define BIT(nr) (1UL << (nr))
#define GENMASK(h, l) (((~0UL) - (1UL << (l)) + 1) & (~0UL >> (63 - (h))))

struct apple_mbox_msg {
	u64 msg0;
	u32 msg1;
};

struct udevice {
	void *priv;
	unsigned long driver_data;
	void *reg_base;
	fdt_size_t reg_size;
};

struct mbox_chan {
	struct udevice *dev;
};

struct ofnode_phandle_args {
	int args_count;
};

struct mbox_ops {
	int (*of_xlate)(struct mbox_chan *chan,
			struct ofnode_phandle_args *args);
	int (*send)(struct mbox_chan *chan, const void *data);
	int (*recv)(struct mbox_chan *chan, void *data);
};

static void *dev_get_priv(struct udevice *dev) { return dev->priv; }
static unsigned long dev_get_driver_data(struct udevice *dev)
{
	return dev->driver_data;
}

static void *dev_read_addr_ptr(struct udevice *dev)
{
	return dev->reg_base;
}

static void *dev_read_addr_size_index_ptr(const struct udevice *dev, int index,
					  fdt_size_t *size)
{
	assert(index == 0);
	if (!dev->reg_base)
		return NULL;
	if (size)
		*size = dev->reg_size;
	return dev->reg_base;
}

#define cpu_to_le64(x) ((u64)(x))
#define le64_to_cpu(x) ((u64)(x))
#define wmb() __sync_synchronize()
#define rmb() __sync_synchronize()

/* 4 KiB 16-byte-aligned MMIO backing store covering both ASC v4 and T8152. */
#define MMIO_SIZE 0x1000
static _Alignas(16) unsigned char mmio_buf[MMIO_SIZE];

static int stat_reads;
static int a2i_msg0_writes;
static int a2i_msg1_writes;
static int fifo_msg0_writes;
static int fifo_msg1_writes;
static int drain_after_polls;
static bool fill_on_msg1_write;
static int mmio_ops;

static void reset_mmio(void)
{
	memset(mmio_buf, 0, sizeof(mmio_buf));
	stat_reads = 0;
	a2i_msg0_writes = 0;
	a2i_msg1_writes = 0;
	fifo_msg0_writes = 0;
	fifo_msg1_writes = 0;
	drain_after_polls = -1;
	fill_on_msg1_write = false;
	mmio_ops = 0;
}

static u32 readl(const void *addr)
{
	uintptr_t off = (uintptr_t)addr - (uintptr_t)mmio_buf;
	u32 val;

	assert(off + sizeof(u32) <= MMIO_SIZE && (off & 3) == 0);
	mmio_ops++;
	if (off == 0x110 || off == 0x20) {
		stat_reads++;
		if (drain_after_polls > 0 && stat_reads >= drain_after_polls) {
			if (off == 0x110) {
				u32 cur;
				memcpy(&cur, mmio_buf + off, sizeof(cur));
				cur &= ~(u32)BIT(16);
				memcpy(mmio_buf + off, &cur, sizeof(cur));
			} else {
				u32 cur;
				memcpy(&cur, mmio_buf + off, sizeof(cur));
				cur |= (1U << 8);
				memcpy(mmio_buf + off, &cur, sizeof(cur));
			}
		}
	}
	memcpy(&val, mmio_buf + off, sizeof(val));
	return val;
}

static u64 readq(const void *addr)
{
	uintptr_t off = (uintptr_t)addr - (uintptr_t)mmio_buf;
	u64 val;

	assert(off + sizeof(u64) <= MMIO_SIZE && (off & 7) == 0);
	mmio_ops++;
	memcpy(&val, mmio_buf + off, sizeof(val));
	return val;
}

static void writeq(u64 val, void *addr)
{
	uintptr_t off = (uintptr_t)addr - (uintptr_t)mmio_buf;

	assert(off + sizeof(u64) <= MMIO_SIZE && (off & 7) == 0);
	mmio_ops++;
	if (off == 0x800)
		a2i_msg0_writes++;
	else if (off == 0x808) {
		a2i_msg1_writes++;
		if (fill_on_msg1_write) {
			u32 cur;
			memcpy(&cur, mmio_buf + 0x110, sizeof(cur));
			cur |= (u32)BIT(16);
			memcpy(mmio_buf + 0x110, &cur, sizeof(cur));
		}
	} else if (off == 0x10) {
		fifo_msg0_writes++;
	} else if (off == 0x18) {
		fifo_msg1_writes++;
	}
	memcpy(mmio_buf + off, &val, sizeof(val));
}

static void set_u32(uintptr_t off, u32 val)
{
	memcpy(mmio_buf + off, &val, sizeof(val));
}

static void set_u64(uintptr_t off, u64 val)
{
	memcpy(mmio_buf + off, &val, sizeof(val));
}

static u64 get_u64(uintptr_t off)
{
	u64 val;
	memcpy(&val, mmio_buf + off, sizeof(val));
	return val;
}

/* Bounded deterministic poll mock (max 8 iterations). */
#define readl_poll_sleep_timeout(addr, val, cond, sleep_us, timeout_us) ({ \
	int _ret = -ETIMEDOUT; \
	(void)(sleep_us); \
	(void)(timeout_us); \
	for (int _i = 0; _i < 8; _i++) { \
		(val) = readl(addr); \
		if (cond) { \
			_ret = 0; \
			break; \
		} \
	} \
	_ret; \
})

''' + production + '\n' + test_main

    cfile = tmp_path / f'{name}.c'
    binfile = tmp_path / name
    cfile.write_text(harness)
    cmd = [
        'cc', '-std=gnu11', '-O1', '-g',
        '-Wall', '-Wextra', '-Wno-unused-parameter', '-Wno-unused-function',
        '-Werror',
        '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
        *extra_cflags,
        str(cfile), '-o', str(binfile),
    ]
    subprocess.run(cmd, check=True)
    subprocess.run([str(binfile)], check=True)


def test_asc_v4_send_polls_before_write_and_handles_full_fifo(tmp_path):
    body = r'''
int main(void)
{
	struct apple_mbox_priv priv = { .base = mmio_buf, .counted_fifo = false };
	struct udevice dev = { .priv = &priv };
	struct mbox_chan chan = { .dev = &dev };
	struct apple_mbox_msg msg = { .msg0 = 0x1122334455667788ULL, .msg1 = 0x20 };

	/* Case 1: A2I FIFO is already full and never drains -> -ETIMEDOUT with ZERO writes. */
	reset_mmio();
	set_u32(REG_A2I_STAT, REG_A2I_STAT_FULL);
	assert(apple_mbox_ops.send(&chan, &msg) == -ETIMEDOUT);
	assert(a2i_msg0_writes == 0 && a2i_msg1_writes == 0);
	assert(get_u64(REG_A2I_MSG0) == 0 && get_u64(REG_A2I_MSG1) == 0);

	/* Case 2: A2I FIFO is full on entry but drains on poll #3 -> writes after space frees. */
	reset_mmio();
	set_u32(REG_A2I_STAT, REG_A2I_STAT_FULL);
	drain_after_polls = 3;
	assert(apple_mbox_ops.send(&chan, &msg) == 0);
	assert(stat_reads == 3);
	assert(a2i_msg0_writes == 1 && a2i_msg1_writes == 1);
	assert(get_u64(REG_A2I_MSG0) == msg.msg0);
	assert(get_u64(REG_A2I_MSG1) == msg.msg1);

	/* Case 3: A2I FIFO has 1 free slot, becomes FULL upon push and stays FULL ->
	 * message was accepted so send must return 0 (not false -ETIMEDOUT). */
	reset_mmio();
	fill_on_msg1_write = true;
	assert(apple_mbox_ops.send(&chan, &msg) == 0);
	assert(a2i_msg0_writes == 1 && a2i_msg1_writes == 1);
	assert(get_u64(REG_A2I_MSG0) == msg.msg0);
	assert(get_u64(REG_A2I_MSG1) == msg.msg1);

	/* Case 4: ASC v4 receive empty vs non-empty. */
	reset_mmio();
	set_u32(REG_I2A_STAT, REG_I2A_STAT_EMPTY);
	struct apple_mbox_msg rx = { 0 };
	assert(apple_mbox_ops.recv(&chan, &rx) == -ENODATA);

	set_u32(REG_I2A_STAT, 0);
	set_u64(REG_I2A_MSG0, 0xaabbccddeeff0011ULL);
	set_u64(REG_I2A_MSG1, 0xdead000000000042ULL);
	assert(apple_mbox_ops.recv(&chan, &rx) == 0);
	assert(rx.msg0 == 0xaabbccddeeff0011ULL);
	assert(rx.msg1 == 0x42U);
	return 0;
}
'''
    _build_and_run(tmp_path, 'test_asc_v4', body)


def test_counted_fifo_send_and_recv(tmp_path):
    body = r'''
int main(void)
{
	struct apple_mbox_priv priv = { .base = mmio_buf, .counted_fifo = true };
	struct udevice dev = { .priv = &priv };
	struct mbox_chan chan = { .dev = &dev };
	struct apple_mbox_msg msg = { .msg0 = 0xfeedfacecafebeefULL, .msg1 = 0x15 };
	struct apple_mbox_msg rx = { 0 };

	/* TX_FREE == 0 -> -ETIMEDOUT without writing A2I registers. */
	reset_mmio();
	set_u32(REG_FIFO_STAT, 0);
	assert(apple_mbox_ops.send(&chan, &msg) == -ETIMEDOUT);
	assert(get_u64(REG_FIFO_A2I_MSG0) == 0 && get_u64(REG_FIFO_A2I_MSG1) == 0);

	/* TX_FREE becomes non-zero on poll #2 -> writes both words and returns 0. */
	reset_mmio();
	drain_after_polls = 2;
	assert(apple_mbox_ops.send(&chan, &msg) == 0);
	assert(stat_reads == 2);
	assert(get_u64(REG_FIFO_A2I_MSG0) == msg.msg0);
	assert(get_u64(REG_FIFO_A2I_MSG1) == (u64)msg.msg1);

	/* RX_COUNT == 0 -> -ENODATA; RX_COUNT > 0 -> reads msg0/msg1. */
	reset_mmio();
	set_u32(REG_FIFO_STAT, 0);
	assert(apple_mbox_ops.recv(&chan, &rx) == -ENODATA);

	set_u32(REG_FIFO_STAT, 1);
	set_u64(REG_FIFO_I2A_MSG0, 0x0123456789abcdefULL);
	set_u64(REG_FIFO_I2A_MSG1, 0xbadc0ffe00000033ULL);
	assert(apple_mbox_ops.recv(&chan, &rx) == 0);
	assert(rx.msg0 == 0x0123456789abcdefULL);
	assert(rx.msg1 == 0x33U);
	return 0;
}
'''
    _build_and_run(tmp_path, 'test_counted_fifo_generic', body)
    if platform.machine() == 'aarch64':
        _build_and_run(tmp_path, 'test_counted_fifo_arm64', body,
                       extra_cflags=('-DCONFIG_ARM64',))


def test_null_data_rejected(tmp_path):
    body = r'''
int main(void)
{
	struct apple_mbox_priv priv = { .base = mmio_buf, .counted_fifo = false };
	struct udevice dev = { .priv = &priv };
	struct mbox_chan chan = { .dev = &dev };

	/* ASC v4 NULL data must fail with -EINVAL and touch zero MMIO registers. */
	reset_mmio();
	assert(apple_mbox_ops.send(&chan, NULL) == -EINVAL);
	assert(apple_mbox_ops.recv(&chan, NULL) == -EINVAL);
	assert(mmio_ops == 0);

	/* Counted FIFO NULL data must also fail with -EINVAL with zero MMIO ops. */
	priv.counted_fifo = true;
	reset_mmio();
	set_u32(REG_FIFO_STAT, (1U << 8) | 1U);
	assert(apple_mbox_ops.send(&chan, NULL) == -EINVAL);
	assert(apple_mbox_ops.recv(&chan, NULL) == -EINVAL);
	assert(mmio_ops == 0);
	return 0;
}
'''
    _build_and_run(tmp_path, 'test_null_data', body)


def test_probe_validates_base_alignment_and_window_size(tmp_path):
    body = r'''
int main(void)
{
	struct apple_mbox_priv priv;
	struct udevice dev;
	struct mbox_chan chan = { .dev = &dev };
	struct ofnode_phandle_args args;

	/* of_xlate accepts 0 cells and rejects non-zero cells. */
	args.args_count = 0;
	assert(apple_mbox_ops.of_xlate(&chan, &args) == 0);
	args.args_count = 1;
	assert(apple_mbox_ops.of_xlate(&chan, &args) == -EINVAL);

	/* NULL MMIO base rejected. */
	memset(&priv, 0, sizeof(priv));
	dev = (struct udevice){ .priv = &priv, .driver_data = 0, .reg_base = NULL, .reg_size = 0x4000 };
	assert(apple_mbox_probe(&dev) == -EINVAL);

	/* Unaligned MMIO base rejected (both ASC v4 and counted FIFO). */
	dev = (struct udevice){ .priv = &priv, .driver_data = 0, .reg_base = mmio_buf + 4, .reg_size = 0x4000 };
	assert(apple_mbox_probe(&dev) == -EINVAL);
	dev = (struct udevice){ .priv = &priv, .driver_data = 1, .reg_base = mmio_buf + 4, .reg_size = 0x80 };
	assert(apple_mbox_probe(&dev) == -EINVAL);

	/* Undersized MMIO register window rejected (ASC v4 needs 0x840, counted FIFO needs 0x24). */
	dev = (struct udevice){ .priv = &priv, .driver_data = 0, .reg_base = mmio_buf, .reg_size = 0x83f };
	assert(apple_mbox_probe(&dev) == -EINVAL);
	dev = (struct udevice){ .priv = &priv, .driver_data = 1, .reg_base = mmio_buf, .reg_size = 0x23 };
	assert(apple_mbox_probe(&dev) == -EINVAL);

	/* Exact minimum valid windows succeed and set counted_fifo correctly. */
	memset(&priv, 0, sizeof(priv));
	dev = (struct udevice){ .priv = &priv, .driver_data = 0, .reg_base = mmio_buf, .reg_size = 0x840 };
	assert(apple_mbox_probe(&dev) == 0);
	assert(priv.base == mmio_buf && !priv.counted_fifo);

	memset(&priv, 0, sizeof(priv));
	dev = (struct udevice){ .priv = &priv, .driver_data = 1, .reg_base = mmio_buf, .reg_size = 0x24 };
	assert(apple_mbox_probe(&dev) == 0);
	assert(priv.base == mmio_buf && priv.counted_fifo);
	return 0;
}
'''
    _build_and_run(tmp_path, 'test_probe', body)
