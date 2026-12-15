# SPDX-License-Identifier: GPL-2.0+
"""Host ASan/UBSan tests for drivers/spi/apple_spi.c."""

from pathlib import Path
import subprocess
import pytest


STUB_HEADERS = {
    "dm.h": r"""
#ifndef _STUB_DM_H
#define _STUB_DM_H
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
typedef unsigned int uint;
typedef unsigned long ulong;

enum {
	UCLASS_SPI = 1,
};

struct udevice_id {
	const char *compatible;
};

struct udevice {
	struct udevice *parent;
	void *priv;
	void *addr;
};

struct driver {
	const char *name;
	int id;
	const struct udevice_id *of_match;
	int (*probe)(struct udevice *dev);
	size_t priv_auto;
	const void *ops;
};

#define U_BOOT_DRIVER(name) static struct driver __maybe_unused _uboot_drv_##name
#define __maybe_unused __attribute__((unused))
#define DIV_ROUND_UP(n, d) (((n) + (d) - 1) / (d))
#define DIV_ROUND_UP_ULL(ll, d) (((ll) + (d) - 1) / (d))
#ifndef U32_MAX
#define U32_MAX UINT32_MAX
#endif

static inline void *dev_get_priv(const struct udevice *dev) { return dev->priv; }
static inline void *dev_read_addr_ptr(const struct udevice *dev) { return dev->addr; }

unsigned long get_timer(unsigned long base);
#endif
""",
    "clk.h": r"""
#ifndef _STUB_CLK_H
#define _STUB_CLK_H
#include <dm.h>
struct clk {
	int id;
};
int clk_get_by_index(struct udevice *dev, int index, struct clk *clk);
ulong clk_get_rate(struct clk *clk);
#endif
""",
    "div64.h": r"""
#ifndef _STUB_DIV64_H
#define _STUB_DIV64_H
#endif
""",
    "spi.h": r"""
#ifndef _STUB_SPI_H
#define _STUB_SPI_H
#include <dm.h>
#define SPI_XFER_BEGIN	(1UL << 0)
#define SPI_XFER_END	(1UL << 1)
struct dm_spi_ops {
	int (*xfer)(struct udevice *dev, unsigned int bitlen,
		    const void *dout, void *din, unsigned long flags);
	int (*set_speed)(struct udevice *bus, uint hz);
	int (*set_mode)(struct udevice *bus, uint mode);
};
#endif
""",
    "asm/io.h": r"""
#ifndef _STUB_ASM_IO_H
#define _STUB_ASM_IO_H
#include <stdint.h>
uint32_t mock_readl(const volatile void *addr);
void mock_writel(uint32_t val, volatile void *addr);
#define readl(addr) mock_readl(addr)
#define writel(val, addr) mock_writel((val), (addr))
#endif
""",
    "linux/bitfield.h": r"""
#ifndef _STUB_BITFIELD_H
#define _STUB_BITFIELD_H
#include <stdint.h>
#define BIT(nr) (1UL << (nr))
#define GENMASK(h, l) (((~0UL) - (1UL << (l)) + 1) & (~0UL >> (64 - 1 - (h))))
#define __bf_shf(x) (__builtin_ffsll(x) - 1)
#define FIELD_PREP(_mask, _val) (((uint32_t)(_val) << __bf_shf(_mask)) & (uint32_t)(_mask))
#define FIELD_GET(_mask, _reg) ((uint32_t)(((uint32_t)(_reg) & (uint32_t)(_mask)) >> __bf_shf(_mask)))
#endif
""",
    "linux/delay.h": r"""
#ifndef _STUB_DELAY_H
#define _STUB_DELAY_H
#endif
""",
    "linux/err.h": r"""
#ifndef _STUB_ERR_H
#define _STUB_ERR_H
#define MAX_ERRNO 4095
#define IS_ERR_VALUE(x) ((unsigned long)(x) >= (unsigned long)-MAX_ERRNO)
#endif
""",
    "linux/kernel.h": r"""
#ifndef _STUB_KERNEL_H
#define _STUB_KERNEL_H
#include <dm.h>
#endif
""",
}

HARNESS_C = r"""
#include <assert.h>
#include <dm.h>
#include <clk.h>
#include <spi.h>
#include <linux/err.h>

static u32 mmio_regs[0x200 / 4];
static int mock_clk_get_ret;
static ulong mock_clk_rate;
static unsigned long mock_timer_ms;
static unsigned long mock_timer_step_ms;

static bool dead_mmio_mode;
static bool loopback_mode;
static u8 tx_fifo[64];
static size_t tx_fifo_count;
static u8 rx_fifo[64];
static size_t rx_fifo_head;
static size_t rx_fifo_tail;
static size_t txdata_writes;
static size_t total_writes;

unsigned long get_timer(unsigned long base)
{
	unsigned long cur = mock_timer_ms;
	mock_timer_ms += mock_timer_step_ms;
	return cur - base;
}

int clk_get_by_index(struct udevice *dev, int index, struct clk *clk)
{
	(void)dev;
	(void)index;
	clk->id = 0;
	return mock_clk_get_ret;
}

ulong clk_get_rate(struct clk *clk)
{
	(void)clk;
	return mock_clk_rate;
}

uint32_t mock_readl(const volatile void *addr)
{
	uintptr_t off = (uintptr_t)addr - (uintptr_t)mmio_regs;
	assert((off & 3) == 0 && off < sizeof(mmio_regs));
	if (dead_mmio_mode)
		return 0xffffffffU;
	if (loopback_mode) {
		if (off == 0x10c) { /* APPLE_SPI_FIFOSTAT */
			/* Simulate 1 byte draining from TX->RX on each poll once running */
			if ((mmio_regs[0] & 1U) && tx_fifo_count > 0 &&
			    (rx_fifo_tail - rx_fifo_head) < 16) {
				u8 b = tx_fifo[0];
				memmove(tx_fifo, tx_fifo + 1, tx_fifo_count - 1);
				tx_fifo_count--;
				rx_fifo[rx_fifo_tail++] = (u8)(b ^ 0x5a);
			}
			u32 tx_lvl = (u32)tx_fifo_count;
			u32 rx_lvl = (u32)(rx_fifo_tail - rx_fifo_head);
			return (tx_lvl << 8) | (rx_lvl << 24);
		}
		if (off == 0x020) { /* APPLE_SPI_RXDATA */
			assert(rx_fifo_head < rx_fifo_tail);
			return rx_fifo[rx_fifo_head++];
		}
	}
	return mmio_regs[off / 4];
}

void mock_writel(uint32_t val, volatile void *addr)
{
	uintptr_t off = (uintptr_t)addr - (uintptr_t)mmio_regs;
	assert((off & 3) == 0 && off < sizeof(mmio_regs));
	total_writes++;
	mmio_regs[off / 4] = val;
	if (off == 0x010) { /* APPLE_SPI_TXDATA */
		txdata_writes++;
		if (loopback_mode) {
			assert(tx_fifo_count < 16);
			tx_fifo[tx_fifo_count++] = (u8)val;
		}
	}
}

#include "drivers/spi/apple_spi.c"

static void reset_env(void)
{
	memset(mmio_regs, 0, sizeof(mmio_regs));
	mock_clk_get_ret = 0;
	mock_clk_rate = 24000000UL;
	mock_timer_ms = 0;
	mock_timer_step_ms = 0;
	dead_mmio_mode = false;
	loopback_mode = false;
	tx_fifo_count = 0;
	rx_fifo_head = 0;
	rx_fifo_tail = 0;
	txdata_writes = 0;
	total_writes = 0;
}

static int case_tx_fifo_underflow(void)
{
	struct apple_spi_priv priv = { .base = mmio_regs, .clkfreq = 24000000U };
	u8 buf[64];
	const void *dout = buf;
	uint len = sizeof(buf);

	reset_env();
	memset(buf, 0xa5, sizeof(buf));
	dead_mmio_mode = true;

	/* FIFOSTAT == 0xffffffff reports LEVEL_TX == 255 (> FIFO_DEPTH 16). */
	apple_spi_tx(&priv, &len, &dout);
	if (txdata_writes != 0 || len != sizeof(buf)) {
		fprintf(stderr, "FAIL: tx wrote %zu bytes on LEVEL_TX=255 (remaining len=%u)\n",
			txdata_writes, len);
		return 1;
	}

	/* Also verify a level exactly equal to FIFO_DEPTH (16) writes 0 bytes. */
	dead_mmio_mode = false;
	mmio_regs[APPLE_SPI_FIFOSTAT / 4] = FIELD_PREP(APPLE_SPI_FIFOSTAT_LEVEL_TX, 16);
	apple_spi_tx(&priv, &len, &dout);
	if (txdata_writes != 0 || len != sizeof(buf)) {
		fprintf(stderr, "FAIL: tx wrote %zu bytes when FIFO was full (level=16)\n",
			txdata_writes);
		return 1;
	}

	/* And verify an xfer on dead MMIO (LEVEL_TX=255, LEVEL_RX=0) times out cleanly. */
	mmio_regs[APPLE_SPI_FIFOSTAT / 4] = FIELD_PREP(APPLE_SPI_FIFOSTAT_LEVEL_TX, 255);
	mock_timer_step_ms = 100;
	struct udevice bus = { .priv = &priv, .addr = mmio_regs };
	struct udevice slave = { .parent = &bus };
	int ret = apple_spi_xfer(&slave, sizeof(buf) * 8, buf, NULL,
				 SPI_XFER_BEGIN | SPI_XFER_END);
	if (ret != -ETIMEDOUT || txdata_writes != 0) {
		fprintf(stderr, "FAIL: xfer expected -ETIMEDOUT with 0 tx writes, got ret=%d writes=%zu\n",
			ret, txdata_writes);
		return 1;
	}
	return 0;
}

static int case_set_speed_zero(void)
{
	struct apple_spi_priv priv = { .base = mmio_regs, .clkfreq = 24000000U };
	struct udevice dev = { .priv = &priv, .addr = mmio_regs };

	reset_env();
	mmio_regs[APPLE_SPI_CLKDIV / 4] = 0x123;

	int ret = apple_spi_set_speed(&dev, 0);
	if (ret != -EINVAL || mmio_regs[APPLE_SPI_CLKDIV / 4] != 0x123) {
		fprintf(stderr, "FAIL: set_speed(0) ret=%d clkdiv=0x%x\n",
			ret, mmio_regs[APPLE_SPI_CLKDIV / 4]);
		return 1;
	}

	priv.clkfreq = 0;
	ret = apple_spi_set_speed(&dev, 1000000U);
	if (ret != -EINVAL) {
		fprintf(stderr, "FAIL: set_speed with clkfreq=0 ret=%d\n", ret);
		return 1;
	}
	return 0;
}

static int case_set_speed_overflow(void)
{
	struct apple_spi_priv priv = { .base = mmio_regs, .clkfreq = 4000000000U };
	struct udevice dev = { .priv = &priv, .addr = mmio_regs };

	reset_env();
	/* 4e9 + 4e8 - 1 overflows 32-bit uint; true ceil(4e9 / 4e8) == 10, not 0->2. */
	int ret = apple_spi_set_speed(&dev, 400000000U);
	if (ret != 0 || mmio_regs[APPLE_SPI_CLKDIV / 4] != 10) {
		fprintf(stderr, "FAIL: expected clkdiv=10, got ret=%d clkdiv=%u\n",
			ret, mmio_regs[APPLE_SPI_CLKDIV / 4]);
		return 1;
	}

	/* Verify min/max clamping still works. */
	priv.clkfreq = 24000000U;
	assert(apple_spi_set_speed(&dev, 50000000U) == 0);
	assert(mmio_regs[APPLE_SPI_CLKDIV / 4] == APPLE_SPI_CLKDIV_MIN);
	assert(apple_spi_set_speed(&dev, 1000U) == 0);
	assert(mmio_regs[APPLE_SPI_CLKDIV / 4] == APPLE_SPI_CLKDIV_MAX);
	return 0;
}

static int case_probe_clk_rate(void)
{
	struct apple_spi_priv priv;
	struct udevice dev = { .priv = &priv, .addr = mmio_regs };

	/* IS_ERR_VALUE from clk_get_rate() must fail probe without touching HW. */
	reset_env();
	memset(&priv, 0, sizeof(priv));
	mock_clk_rate = (ulong)-ENOSYS;
	int ret = apple_spi_probe(&dev);
	if (ret != -ENOSYS || total_writes != 0) {
		fprintf(stderr, "FAIL: IS_ERR_VALUE(-ENOSYS) returned %d (writes=%zu)\n",
			ret, total_writes);
		return 1;
	}

	/* Zero clock rate must be rejected. */
	reset_env();
	memset(&priv, 0, sizeof(priv));
	mock_clk_rate = 0;
	ret = apple_spi_probe(&dev);
	if (ret != -EINVAL || total_writes != 0) {
		fprintf(stderr, "FAIL: rate=0 returned %d (writes=%zu)\n", ret, total_writes);
		return 1;
	}

	/* Rate exceeding U32_MAX must not silently truncate to 0/small u32. */
	reset_env();
	memset(&priv, 0, sizeof(priv));
	mock_clk_rate = (ulong)U32_MAX + 1UL;
	ret = apple_spi_probe(&dev);
	if (ret != -EINVAL || total_writes != 0) {
		fprintf(stderr, "FAIL: rate>U32_MAX returned %d (writes=%zu)\n", ret, total_writes);
		return 1;
	}

	/* Valid clock rate succeeds and records clkfreq. */
	reset_env();
	memset(&priv, 0, sizeof(priv));
	mock_clk_rate = 24000000UL;
	ret = apple_spi_probe(&dev);
	if (ret != 0 || priv.clkfreq != 24000000U || total_writes == 0) {
		fprintf(stderr, "FAIL: valid probe returned %d clkfreq=%u\n", ret, priv.clkfreq);
		return 1;
	}
	return 0;
}

static int case_normal_xfer(void)
{
	struct apple_spi_priv priv;
	struct udevice bus = { .priv = &priv, .addr = mmio_regs };
	struct udevice slave = { .parent = &bus };
	u8 tx[24], rx[24];

	reset_env();
	memset(&priv, 0, sizeof(priv));
	assert(apple_spi_probe(&bus) == 0);
	loopback_mode = true;
	for (size_t i = 0; i < sizeof(tx); i++)
		tx[i] = (u8)(0x10 + i);
	memset(rx, 0, sizeof(rx));

	int ret = apple_spi_xfer(&slave, sizeof(tx) * 8, tx, rx,
				 SPI_XFER_BEGIN | SPI_XFER_END);
	if (ret != 0) {
		fprintf(stderr, "FAIL: normal xfer returned %d\n", ret);
		return 1;
	}
	for (size_t i = 0; i < sizeof(tx); i++) {
		if (rx[i] != (u8)(tx[i] ^ 0x5a)) {
			fprintf(stderr, "FAIL: rx[%zu]=0x%02x expected 0x%02x\n",
				i, rx[i], (u8)(tx[i] ^ 0x5a));
			return 1;
		}
	}
	if (mmio_regs[APPLE_SPI_PIN / 4] != APPLE_SPI_PIN_CS) {
		fprintf(stderr, "FAIL: CS not deasserted after SPI_XFER_END\n");
		return 1;
	}
	return 0;
}

int main(int argc, char **argv)
{
	assert(argc == 2);
	if (!strcmp(argv[1], "tx_fifo_underflow"))
		return case_tx_fifo_underflow();
	if (!strcmp(argv[1], "set_speed_zero"))
		return case_set_speed_zero();
	if (!strcmp(argv[1], "set_speed_overflow"))
		return case_set_speed_overflow();
	if (!strcmp(argv[1], "probe_clk_rate"))
		return case_probe_clk_rate();
	if (!strcmp(argv[1], "normal_xfer"))
		return case_normal_xfer();
	fprintf(stderr, "unknown case: %s\n", argv[1]);
	return 2;
}
"""


@pytest.fixture(scope="module")
def apple_spi_harness(tmp_path_factory):
    repo = Path(__file__).resolve().parents[3]
    build = tmp_path_factory.mktemp("apple_spi")
    inc = build / "include"
    for rel, content in STUB_HEADERS.items():
        path = inc / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    src = build / "harness.c"
    src.write_text(HARNESS_C)
    exe = build / "apple_spi_test"

    subprocess.run(
        [
            "cc",
            "-std=gnu11",
            "-O1",
            "-g",
            "-Wall",
            "-Wextra",
            "-Wno-unused-parameter",
            "-Werror",
            "-fsanitize=address,undefined",
            "-fno-sanitize-recover=all",
            f"-I{inc}",
            f"-I{repo}",
            str(src),
            "-o",
            str(exe),
        ],
        check=True,
    )
    return exe


@pytest.mark.parametrize(
    "case",
    [
        "tx_fifo_underflow",
        "set_speed_zero",
        "set_speed_overflow",
        "probe_clk_rate",
        "normal_xfer",
    ],
)
def test_apple_spi(apple_spi_harness, case):
    res = subprocess.run([str(apple_spi_harness), case], capture_output=True, text=True)
    assert res.returncode == 0, f"case {case} failed (rc={res.returncode}):\n{res.stderr}"
