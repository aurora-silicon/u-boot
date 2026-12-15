# SPDX-License-Identifier: GPL-2.0+
"""Host ASan/UBSan tests for drivers/watchdog/apple_wdt.c."""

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

typedef uint32_t u32;
typedef uint64_t u64;
typedef unsigned long ulong;

enum {
	UCLASS_WDT = 1,
};

struct udevice_id {
	const char *compatible;
};

struct udevice {
	void *priv;
	void *addr;
};

struct driver {
	const char *name;
	int id;
	const struct udevice_id *of_match;
	size_t priv_auto;
	int (*probe)(struct udevice *dev);
	const void *ops;
};

#define U_BOOT_DRIVER(name) static struct driver __maybe_unused _uboot_drv_##name
#define __maybe_unused __attribute__((unused))
#define BIT(nr) (1UL << (nr))
#ifndef U32_MAX
#define U32_MAX UINT32_MAX
#endif
#ifndef U64_MAX
#define U64_MAX UINT64_MAX
#endif

static inline void *dev_get_priv(const struct udevice *dev) { return dev->priv; }
static inline void *dev_read_addr_ptr(const struct udevice *dev) { return dev->addr; }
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
int clk_enable(struct clk *clk);
int clk_disable(struct clk *clk);
ulong clk_get_rate(struct clk *clk);
#endif
""",
    "wdt.h": r"""
#ifndef _STUB_WDT_H
#define _STUB_WDT_H
#include <dm.h>
struct wdt_ops {
	int (*start)(struct udevice *dev, u64 timeout_ms, ulong flags);
	int (*stop)(struct udevice *dev);
	int (*reset)(struct udevice *dev);
	int (*expire_now)(struct udevice *dev, ulong flags);
};
#endif
""",
    "asm/io.h": r"""
#ifndef _STUB_ASM_IO_H
#define _STUB_ASM_IO_H
#include <stdint.h>
void mock_writel(uint32_t val, volatile void *addr);
#define writel(val, addr) mock_writel((val), (addr))
#endif
""",
    "linux/delay.h": r"""
#ifndef _STUB_DELAY_H
#define _STUB_DELAY_H
void mock_mdelay(unsigned long ms);
#define mdelay(ms) mock_mdelay((ms))
#endif
""",
    "linux/err.h": r"""
#ifndef _STUB_ERR_H
#define _STUB_ERR_H
#define MAX_ERRNO 4095
#define IS_ERR_VALUE(x) ((unsigned long)(x) >= (unsigned long)-MAX_ERRNO)
#endif
""",
}

HARNESS_C = r"""
#include <assert.h>
#include <dm.h>
#include <clk.h>
#include <wdt.h>
#include <linux/err.h>

static u32 mmio_regs[0x40 / 4];
static unsigned int mmio_write_count;
static int mock_clk_get_ret;
static int mock_clk_enable_ret;
static int mock_clk_enabled;
static ulong mock_clk_rate;
static unsigned long mock_mdelay_total;

void mock_writel(uint32_t val, volatile void *addr)
{
	uintptr_t base = (uintptr_t)mmio_regs;
	uintptr_t ptr = (uintptr_t)addr;

	assert(ptr >= base && ptr + sizeof(u32) <= base + sizeof(mmio_regs));
	assert((ptr - base) % sizeof(u32) == 0);
	mmio_regs[(ptr - base) / sizeof(u32)] = val;
	mmio_write_count++;
}

void mock_mdelay(unsigned long ms)
{
	mock_mdelay_total += ms;
}

int clk_get_by_index(struct udevice *dev, int index, struct clk *clk)
{
	(void)dev;
	(void)index;
	if (mock_clk_get_ret)
		return mock_clk_get_ret;
	clk->id = 42;
	return 0;
}

int clk_enable(struct clk *clk)
{
	assert(clk->id == 42);
	if (mock_clk_enable_ret)
		return mock_clk_enable_ret;
	mock_clk_enabled++;
	return 0;
}

int clk_disable(struct clk *clk)
{
	assert(clk->id == 42);
	mock_clk_enabled--;
	return 0;
}

ulong clk_get_rate(struct clk *clk)
{
	assert(clk->id == 42);
	return mock_clk_rate;
}

#include DRIVER_C_PATH

static void reset_env(struct udevice *dev, struct apple_wdt_priv *priv)
{
	memset(mmio_regs, 0, sizeof(mmio_regs));
	mmio_write_count = 0;
	mock_clk_get_ret = 0;
	mock_clk_enable_ret = 0;
	mock_clk_enabled = 0;
	mock_clk_rate = 24000000UL;
	mock_mdelay_total = 0;
	memset(priv, 0, sizeof(*priv));
	dev->priv = priv;
	dev->addr = mmio_regs;
}

static int test_normal_ops(void)
{
	struct udevice dev;
	struct apple_wdt_priv priv;
	int ret;

	reset_env(&dev, &priv);
	ret = apple_wdt_probe(&dev);
	if (ret != 0 || priv.clk_rate != 24000000UL || mock_clk_enabled != 1) {
		fprintf(stderr, "probe failed: ret=%d rate=%lu enabled=%d\n",
			ret, priv.clk_rate, mock_clk_enabled);
		return 1;
	}

	/* 1000 ms @ 24 MHz => 24,000,000 ticks */
	ret = apple_wdt_start(&dev, 1000, 0);
	if (ret != 0 ||
	    mmio_regs[APPLE_WDT_CUR_TIME / 4] != 0 ||
	    mmio_regs[APPLE_WDT_BARK_TIME / 4] != 24000000U ||
	    mmio_regs[APPLE_WDT_CTRL / 4] != APPLE_WDT_CTRL_RESET_EN) {
		fprintf(stderr, "start(1000) failed: ret=%d bark=%u ctrl=%#x\n",
			ret, mmio_regs[APPLE_WDT_BARK_TIME / 4],
			mmio_regs[APPLE_WDT_CTRL / 4]);
		return 1;
	}

	/* Largest valid timeout_ms @ 24 MHz: 178956 ms => 4294944000 ticks <= U32_MAX */
	ret = apple_wdt_start(&dev, 178956ULL, 0);
	if (ret != 0 || mmio_regs[APPLE_WDT_BARK_TIME / 4] != 4294944000U) {
		fprintf(stderr, "start(max) failed: ret=%d bark=%u\n",
			ret, mmio_regs[APPLE_WDT_BARK_TIME / 4]);
		return 1;
	}

	/* Just over U32_MAX ticks: 178957 ms => 4294968000 ticks > U32_MAX */
	mmio_write_count = 0;
	ret = apple_wdt_start(&dev, 178957ULL, 0);
	if (ret != -EINVAL || mmio_write_count != 0) {
		fprintf(stderr, "start(over U32_MAX) failed: ret=%d writes=%u\n",
			ret, mmio_write_count);
		return 1;
	}

	/* Reset clears CUR_TIME */
	mmio_regs[APPLE_WDT_CUR_TIME / 4] = 0x12345;
	if (apple_wdt_reset(&dev) != 0 || mmio_regs[APPLE_WDT_CUR_TIME / 4] != 0) {
		fprintf(stderr, "reset failed\n");
		return 1;
	}

	/* Stop clears CTRL */
	if (apple_wdt_stop(&dev) != 0 || mmio_regs[APPLE_WDT_CTRL / 4] != 0) {
		fprintf(stderr, "stop failed\n");
		return 1;
	}

	/* expire_now arms timeout_ms=0 (BARK_TIME=0) and waits 50 ms */
	ret = apple_wdt_expire_now(&dev, 0);
	if (ret != 0 ||
	    mmio_regs[APPLE_WDT_BARK_TIME / 4] != 0 ||
	    mmio_regs[APPLE_WDT_CTRL / 4] != APPLE_WDT_CTRL_RESET_EN ||
	    mock_mdelay_total != 50) {
		fprintf(stderr, "expire_now failed: ret=%d bark=%u ctrl=%#x delay=%lu\n",
			ret, mmio_regs[APPLE_WDT_BARK_TIME / 4],
			mmio_regs[APPLE_WDT_CTRL / 4], mock_mdelay_total);
		return 1;
	}

	return 0;
}

static int test_start_mul_overflow(void)
{
	struct udevice dev;
	struct apple_wdt_priv priv;
	int ret;

	reset_env(&dev, &priv);
	assert(apple_wdt_probe(&dev) == 0);

	/*
	 * 768614336405 * 24000000 wraps mod 2^64 to 10448384, which divides
	 * by 1000 to 10448 (~0.43 ms) <= U32_MAX if multiplication overflows.
	 */
	mmio_write_count = 0;
	ret = apple_wdt_start(&dev, 768614336405ULL, 0);
	if (ret != -EINVAL || mmio_write_count != 0) {
		fprintf(stderr, "mul overflow not rejected: ret=%d writes=%u bark=%u\n",
			ret, mmio_write_count, mmio_regs[APPLE_WDT_BARK_TIME / 4]);
		return 1;
	}

	mmio_write_count = 0;
	ret = apple_wdt_start(&dev, U64_MAX, 0);
	if (ret != -EINVAL || mmio_write_count != 0) {
		fprintf(stderr, "U64_MAX timeout not rejected: ret=%d writes=%u\n",
			ret, mmio_write_count);
		return 1;
	}

	return 0;
}

static int test_start_zero_clk_rate(void)
{
	struct udevice dev;
	struct apple_wdt_priv priv;
	int ret;

	reset_env(&dev, &priv);
	priv.base = mmio_regs;
	priv.clk_rate = 0;

	ret = apple_wdt_start(&dev, 5000, 0);
	if (ret != -EINVAL || mmio_write_count != 0) {
		fprintf(stderr, "zero clk_rate not rejected: ret=%d writes=%u bark=%u ctrl=%#x\n",
			ret, mmio_write_count, mmio_regs[APPLE_WDT_BARK_TIME / 4],
			mmio_regs[APPLE_WDT_CTRL / 4]);
		return 1;
	}

	return 0;
}

static int test_probe_clk_rate_errors(void)
{
	struct udevice dev;
	struct apple_wdt_priv priv;
	int ret;

	/* IS_ERR_VALUE(-ENOSYS) must fail probe and disable clock */
	reset_env(&dev, &priv);
	mock_clk_rate = (ulong)-ENOSYS;
	ret = apple_wdt_probe(&dev);
	if (ret != -ENOSYS || mock_clk_enabled != 0) {
		fprintf(stderr, "probe(-ENOSYS) failed: ret=%d enabled=%d rate=%lu\n",
			ret, mock_clk_enabled, priv.clk_rate);
		return 1;
	}

	/* Zero clock rate must fail probe and disable clock */
	reset_env(&dev, &priv);
	mock_clk_rate = 0;
	ret = apple_wdt_probe(&dev);
	if (ret != -EINVAL || mock_clk_enabled != 0) {
		fprintf(stderr, "probe(rate=0) failed: ret=%d enabled=%d\n",
			ret, mock_clk_enabled);
		return 1;
	}

	/* Missing MMIO base */
	reset_env(&dev, &priv);
	dev.addr = NULL;
	ret = apple_wdt_probe(&dev);
	if (ret != -EINVAL || mock_clk_enabled != 0) {
		fprintf(stderr, "probe(NULL base) failed: ret=%d\n", ret);
		return 1;
	}

	/* clk_get_by_index failure */
	reset_env(&dev, &priv);
	mock_clk_get_ret = -ENOENT;
	ret = apple_wdt_probe(&dev);
	if (ret != -ENOENT || mock_clk_enabled != 0) {
		fprintf(stderr, "probe(clk_get err) failed: ret=%d\n", ret);
		return 1;
	}

	/* clk_enable failure */
	reset_env(&dev, &priv);
	mock_clk_enable_ret = -EIO;
	ret = apple_wdt_probe(&dev);
	if (ret != -EIO || mock_clk_enabled != 0) {
		fprintf(stderr, "probe(clk_enable err) failed: ret=%d\n", ret);
		return 1;
	}

	return 0;
}

int main(int argc, char **argv)
{
	if (argc != 2)
		return 2;
	if (!strcmp(argv[1], "normal_ops"))
		return test_normal_ops();
	if (!strcmp(argv[1], "start_mul_overflow"))
		return test_start_mul_overflow();
	if (!strcmp(argv[1], "start_zero_clk_rate"))
		return test_start_zero_clk_rate();
	if (!strcmp(argv[1], "probe_clk_rate_errors"))
		return test_probe_clk_rate_errors();
	return 2;
}
"""


@pytest.fixture(scope="module")
def apple_wdt_bin(tmp_path_factory):
    repo_root = Path(__file__).resolve().parents[3]
    driver_c = repo_root / "drivers" / "watchdog" / "apple_wdt.c"
    build_dir = tmp_path_factory.mktemp("apple_wdt")
    inc_dir = build_dir / "inc"
    for rel, content in STUB_HEADERS.items():
        hdr = inc_dir / rel
        hdr.parent.mkdir(parents=True, exist_ok=True)
        hdr.write_text(content)
    harness = build_dir / "harness.c"
    harness.write_text(HARNESS_C)
    exe = build_dir / "apple_wdt_test"
    cmd = [
        "gcc",
        "-std=gnu11",
        "-O1",
        "-g",
        "-Wall",
        "-Wextra",
        "-Wno-unused-parameter",
        "-Werror",
        "-fsanitize=address,undefined",
        "-fno-sanitize-recover=all",
        f"-I{inc_dir}",
        f'-DDRIVER_C_PATH="{driver_c}"',
        str(harness),
        "-o",
        str(exe),
    ]
    subprocess.run(cmd, check=True)
    return exe


@pytest.mark.parametrize(
    "case",
    [
        "normal_ops",
        "start_mul_overflow",
        "start_zero_clk_rate",
        "probe_clk_rate_errors",
    ],
)
def test_apple_wdt(apple_wdt_bin, case):
    res = subprocess.run(
        [str(apple_wdt_bin), case],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"{case} failed ({res.returncode}):\n{res.stderr}"
