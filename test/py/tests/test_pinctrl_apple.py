# SPDX-License-Identifier: GPL-2.0+
"""Host ASan/UBSan tests for drivers/pinctrl/pinctrl-apple.c."""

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

enum {
	UCLASS_GPIO = 1,
	UCLASS_PINCTRL = 2,
};

typedef struct {
	long of_offset;
} ofnode;

struct ofnode_phandle_args {
	ofnode node;
	int args_count;
	uint32_t args[16];
};

struct udevice_id {
	const char *compatible;
};

struct udevice {
	struct udevice *parent;
	void *priv;
	void *uclass_priv;
	void *addr;
	ofnode node;
};

struct driver {
	const char *name;
	int id;
	const struct udevice_id *of_match;
	int (*bind)(struct udevice *dev);
	int (*probe)(struct udevice *dev);
	size_t priv_auto;
	const void *ops;
};

#define U_BOOT_DRIVER(name) static struct driver __maybe_unused _uboot_drv_##name
#define __maybe_unused __attribute__((unused))

static inline void *dev_get_priv(const struct udevice *dev) { return dev->priv; }
static inline void *dev_get_uclass_priv(const struct udevice *dev) { return dev->uclass_priv; }
static inline void *dev_read_addr_ptr(const struct udevice *dev) { return dev->addr; }
static inline ofnode dev_ofnode(const struct udevice *dev) { return dev->node; }

int dev_read_phandle_with_args(const struct udevice *dev, const char *list_name,
			       const char *cells_name, int cell_count, int index,
			       struct ofnode_phandle_args *out_args);
#endif
""",
    "dm/device-internal.h": r"""
#ifndef _STUB_DM_DEVICE_INTERNAL_H
#define _STUB_DM_DEVICE_INTERNAL_H
#include <dm.h>
int device_bind(struct udevice *parent, const struct driver *drv,
		const char *name, void *plat, ofnode node,
		struct udevice **devp);
#endif
""",
    "dm/pinctrl.h": r"""
#ifndef _STUB_DM_PINCTRL_H
#define _STUB_DM_PINCTRL_H
#include <dm.h>
#define PINNAME_SIZE 10
struct pinctrl_ops {
	int (*set_state)(struct udevice *dev, struct udevice *config);
	int (*get_pins_count)(struct udevice *dev);
	const char *(*get_pin_name)(struct udevice *dev, unsigned selector);
	int (*pinmux_set)(struct udevice *dev, unsigned pin_selector,
			  unsigned func_selector);
	int (*pinmux_property_set)(struct udevice *dev, u32 pinmux_group);
	int (*get_pin_muxing)(struct udevice *dev, unsigned selector,
			      char *buf, int size);
};
static inline int pinctrl_generic_set_state(struct udevice *dev,
					    struct udevice *config)
{
	(void)dev;
	(void)config;
	return 0;
}
#endif
""",
    "dt-bindings/pinctrl/apple.h": r"""
#ifndef _STUB_DT_APPLE_H
#define _STUB_DT_APPLE_H
#define APPLE_PINMUX(pin, func) ((pin) | ((func) << 16))
#define APPLE_PIN(pinmux) ((pinmux) & 0xffff)
#define APPLE_FUNC(pinmux) ((pinmux) >> 16)
#endif
""",
    "asm/io.h": r"""
#ifndef _STUB_ASM_IO_H
#define _STUB_ASM_IO_H
#include <stdint.h>
static inline uint32_t readl(const volatile void *addr)
{
	return *(const volatile uint32_t *)addr;
}
static inline void writel(uint32_t val, volatile void *addr)
{
	*(volatile uint32_t *)addr = val;
}
#endif
""",
    "asm-generic/gpio.h": r"""
#ifndef _STUB_GPIO_H
#define _STUB_GPIO_H
#include <dm.h>
enum {
	GPIOF_INPUT = 0,
	GPIOF_OUTPUT = 1,
};
struct gpio_dev_priv {
	const char *bank_name;
	unsigned int gpio_count;
};
struct dm_gpio_ops {
	int (*get_value)(struct udevice *dev, unsigned offset);
	int (*set_value)(struct udevice *dev, unsigned offset, int value);
	int (*get_function)(struct udevice *dev, unsigned offset);
	int (*direction_input)(struct udevice *dev, unsigned offset);
	int (*direction_output)(struct udevice *dev, unsigned offset, int value);
};
#endif
""",
    "linux/bitfield.h": r"""
#ifndef _STUB_BITFIELD_H
#define _STUB_BITFIELD_H
#include <stdint.h>
#define BIT(nr) (1UL << (nr))
#define GENMASK(h, l) (((~0UL) - (1UL << (l)) + 1) & (~0UL >> (64 - 1 - (h))))
#define __bf_shf(x) (__builtin_ffsll(x) - 1)
#define FIELD_MAX(_mask) ((uint32_t)((_mask) >> __bf_shf(_mask)))
#define FIELD_PREP(_mask, _val) (((uint32_t)(_val) << __bf_shf(_mask)) & (uint32_t)(_mask))
#define FIELD_GET(_mask, _reg) ((uint32_t)(((uint32_t)(_reg) & (uint32_t)(_mask)) >> __bf_shf(_mask)))
#endif
""",
}

HARNESS_C = r"""
#include <assert.h>
#include <dm.h>
#include <dm/device-internal.h>

static int mock_phandle_ret;
static struct ofnode_phandle_args mock_phandle_args;
static int mock_bind_ret;
static int mock_bind_calls;

int dev_read_phandle_with_args(const struct udevice *dev, const char *list_name,
			       const char *cells_name, int cell_count, int index,
			       struct ofnode_phandle_args *out_args)
{
	(void)dev;
	(void)list_name;
	(void)cells_name;
	(void)cell_count;
	(void)index;
	if (mock_phandle_ret)
		return mock_phandle_ret;
	*out_args = mock_phandle_args;
	return 0;
}

int device_bind(struct udevice *parent, const struct driver *drv,
		const char *name, void *plat, ofnode node,
		struct udevice **devp)
{
	(void)parent;
	(void)drv;
	(void)name;
	(void)plat;
	(void)node;
	mock_bind_calls++;
	if (devp)
		*devp = NULL;
	return mock_bind_ret;
}

#include "drivers/pinctrl/pinctrl-apple.c"

static void setup_controller(struct udevice *dev, struct apple_pinctrl_priv *priv,
			     u32 **regs_out, int pin_count)
{
	u32 *regs = calloc(pin_count > 0 ? (size_t)pin_count : 1, sizeof(u32));
	assert(regs != NULL);
	memset(dev, 0, sizeof(*dev));
	memset(priv, 0, sizeof(*priv));
	dev->priv = priv;
	dev->addr = regs;
	mock_phandle_ret = 0;
	mock_phandle_args.args_count = 3;
	mock_phandle_args.args[0] = 0;
	mock_phandle_args.args[1] = 0;
	mock_phandle_args.args[2] = (u32)pin_count;
	mock_bind_ret = 0;
	mock_bind_calls = 0;
	assert(apple_pinctrl_probe(dev) == 0);
	assert(priv->pin_count == pin_count);
	*regs_out = regs;
}

static int case_pinmux_clears_periph(void)
{
	struct udevice dev;
	struct apple_pinctrl_priv priv;
	u32 *regs = NULL;
	char buf[16];

	setup_controller(&dev, &priv, &regs, 8);

	/* Start with periph 1 + output mode + data bit set. */
	regs[3] = FIELD_PREP(REG_GPIO_PERIPH, 1) |
		  FIELD_PREP(REG_GPIO_MODE, REG_GPIO_OUT) |
		  REG_GPIO_DATA;

	/* Switch from periph 1 -> periph 2: must not OR into periph 3. */
	if (apple_pinctrl_pinmux_set(&dev, 3, 2) != 0) {
		fprintf(stderr, "FAIL: pinmux_set(3, 2) failed\n");
		free(regs);
		return 1;
	}
	if (FIELD_GET(REG_GPIO_PERIPH, regs[3]) != 2) {
		fprintf(stderr, "FAIL: expected PERIPH=2, got %u (reg=0x%x)\n",
			FIELD_GET(REG_GPIO_PERIPH, regs[3]), regs[3]);
		free(regs);
		return 1;
	}
	if ((regs[3] & (REG_GPIO_DATA | REG_GPIO_MODE)) != 0 ||
	    !(regs[3] & REG_GPIO_INPUT_ENABLE)) {
		fprintf(stderr, "FAIL: unexpected mode/data/input bits 0x%x\n", regs[3]);
		free(regs);
		return 1;
	}

	/* Switch from periph 2 -> GPIO (func 0): must clear PERIPH to 0. */
	if (apple_pinctrl_pinmux_set(&dev, 3, 0) != 0) {
		fprintf(stderr, "FAIL: pinmux_set(3, 0) failed\n");
		free(regs);
		return 1;
	}
	if (FIELD_GET(REG_GPIO_PERIPH, regs[3]) != 0) {
		fprintf(stderr, "FAIL: expected PERIPH=0 after GPIO mux, got %u\n",
			FIELD_GET(REG_GPIO_PERIPH, regs[3]));
		free(regs);
		return 1;
	}
	if (apple_pinctrl_get_pin_muxing(&dev, 3, buf, sizeof(buf)) != 0 ||
	    strcmp(buf, "gpio") != 0) {
		fprintf(stderr, "FAIL: expected gpio muxing, got '%s'\n", buf);
		free(regs);
		return 1;
	}

	/* pinmux_property_set returns the pin selector on success. */
	if (apple_pinctrl_pinmux_property_set(&dev, APPLE_PINMUX(5, 3)) != 5 ||
	    FIELD_GET(REG_GPIO_PERIPH, regs[5]) != 3) {
		fprintf(stderr, "FAIL: pinmux_property_set(5, 3) mismatch\n");
		free(regs);
		return 1;
	}

	free(regs);
	return 0;
}

static int case_oob_pin_selector(void)
{
	struct udevice dev;
	struct apple_pinctrl_priv priv;
	u32 *regs = NULL;
	char buf[16];

	setup_controller(&dev, &priv, &regs, 8);

	if (apple_pinctrl_pinmux_set(&dev, 8, 1) != -EINVAL) {
		fprintf(stderr, "FAIL: pinmux_set(8, 1) did not return -EINVAL\n");
		free(regs);
		return 1;
	}
	if (apple_pinctrl_pinmux_property_set(&dev, APPLE_PINMUX(12, 1)) != -EINVAL) {
		fprintf(stderr, "FAIL: pinmux_property_set(12, 1) did not return -EINVAL\n");
		free(regs);
		return 1;
	}
	if (apple_pinctrl_get_pin_muxing(&dev, 8, buf, sizeof(buf)) != -EINVAL) {
		fprintf(stderr, "FAIL: get_pin_muxing(8) did not return -EINVAL\n");
		free(regs);
		return 1;
	}

	free(regs);
	return 0;
}

static int case_invalid_func_selector(void)
{
	struct udevice dev;
	struct apple_pinctrl_priv priv;
	u32 *regs = NULL;

	setup_controller(&dev, &priv, &regs, 8);
	regs[1] = FIELD_PREP(REG_GPIO_PERIPH, 2);

	/* REG_GPIO_PERIPH is 2 bits (0..3); func=4 would silently wrap to 0. */
	if (apple_pinctrl_pinmux_set(&dev, 1, 4) != -EINVAL) {
		fprintf(stderr, "FAIL: func=4 was not rejected\n");
		free(regs);
		return 1;
	}
	if (FIELD_GET(REG_GPIO_PERIPH, regs[1]) != 2) {
		fprintf(stderr, "FAIL: invalid func modified pin register\n");
		free(regs);
		return 1;
	}

	free(regs);
	return 0;
}

static int case_muxing_nul_and_size(void)
{
	struct udevice dev;
	struct apple_pinctrl_priv priv;
	u32 *regs = NULL;
	char exact_periph[6];
	char exact_gpio[4];

	setup_controller(&dev, &priv, &regs, 8);
	regs[0] = FIELD_PREP(REG_GPIO_PERIPH, 1);
	regs[1] = 0;

	memset(exact_periph, 0xaa, sizeof(exact_periph));
	if (apple_pinctrl_get_pin_muxing(&dev, 0, exact_periph, sizeof(exact_periph)) != 0 ||
	    exact_periph[sizeof(exact_periph) - 1] != '\0' ||
	    strcmp(exact_periph, "perip") != 0) {
		fprintf(stderr, "FAIL: periph buffer not NUL-terminated\n");
		free(regs);
		return 1;
	}

	memset(exact_gpio, 0xaa, sizeof(exact_gpio));
	if (apple_pinctrl_get_pin_muxing(&dev, 1, exact_gpio, sizeof(exact_gpio)) != 0 ||
	    exact_gpio[sizeof(exact_gpio) - 1] != '\0' ||
	    strcmp(exact_gpio, "gpi") != 0) {
		fprintf(stderr, "FAIL: gpio buffer not NUL-terminated\n");
		free(regs);
		return 1;
	}

	if (apple_pinctrl_get_pin_muxing(&dev, 0, exact_periph, 0) != -EINVAL ||
	    apple_pinctrl_get_pin_muxing(&dev, 0, exact_periph, -1) != -EINVAL ||
	    apple_pinctrl_get_pin_muxing(&dev, 0, NULL, 8) != -EINVAL) {
		fprintf(stderr, "FAIL: invalid size/buf not rejected\n");
		free(regs);
		return 1;
	}

	free(regs);
	return 0;
}

static int case_probe_errors(void)
{
	struct udevice dev;
	struct apple_pinctrl_priv priv;
	u32 dummy[4] = { 0 };

	/* device_bind() failure must propagate from bind(). */
	memset(&dev, 0, sizeof(dev));
	memset(&priv, 0, sizeof(priv));
	dev.priv = &priv;
	dev.addr = dummy;
	mock_phandle_ret = 0;
	mock_phandle_args.args_count = 3;
	mock_phandle_args.args[2] = 4;
	mock_bind_ret = -ENOMEM;
	mock_bind_calls = 0;
	if (apple_pinctrl_bind(&dev) != -ENOMEM) {
		fprintf(stderr, "FAIL: device_bind error was ignored\n");
		return 1;
	}

	/* args_count < 3 must be rejected before reading args[2]. */
	memset(&priv, 0, sizeof(priv));
	mock_phandle_args.args_count = 2;
	mock_phandle_args.args[2] = 4;
	mock_bind_ret = 0;
	mock_bind_calls = 0;
	if (apple_pinctrl_probe(&dev) != -EINVAL || mock_bind_calls != 0) {
		fprintf(stderr, "FAIL: short gpio-ranges args not rejected\n");
		return 1;
	}

	/* Pin count exceeding INT_MAX must be rejected instead of going negative. */
	memset(&priv, 0, sizeof(priv));
	mock_phandle_args.args_count = 3;
	mock_phandle_args.args[2] = (u32)INT_MAX + 1U;
	mock_bind_ret = 0;
	mock_bind_calls = 0;
	if (apple_pinctrl_probe(&dev) != -EINVAL || mock_bind_calls != 0) {
		fprintf(stderr, "FAIL: overflowing pin_count not rejected\n");
		return 1;
	}

	return 0;
}

int main(int argc, char **argv)
{
	assert(argc == 2);
	if (!strcmp(argv[1], "pinmux_clears_periph"))
		return case_pinmux_clears_periph();
	if (!strcmp(argv[1], "oob_pin_selector"))
		return case_oob_pin_selector();
	if (!strcmp(argv[1], "invalid_func_selector"))
		return case_invalid_func_selector();
	if (!strcmp(argv[1], "muxing_nul_and_size"))
		return case_muxing_nul_and_size();
	if (!strcmp(argv[1], "probe_errors"))
		return case_probe_errors();
	fprintf(stderr, "unknown case: %s\n", argv[1]);
	return 2;
}
"""


@pytest.fixture(scope="module")
def pinctrl_harness(tmp_path_factory):
    repo = Path(__file__).resolve().parents[3]
    build = tmp_path_factory.mktemp("pinctrl_apple")
    inc = build / "include"
    for rel, content in STUB_HEADERS.items():
        path = inc / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    src = build / "harness.c"
    src.write_text(HARNESS_C)
    exe = build / "pinctrl_apple_test"

    subprocess.run(
        [
            "cc",
            "-std=gnu11",
            "-O1",
            "-g",
            "-Wall",
            "-Wextra",
            "-Wno-unused-parameter",
            "-Wno-sign-compare",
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
        "pinmux_clears_periph",
        "oob_pin_selector",
        "invalid_func_selector",
        "muxing_nul_and_size",
        "probe_errors",
    ],
)
def test_pinctrl_apple(pinctrl_harness, case):
    res = subprocess.run([str(pinctrl_harness), case], capture_output=True, text=True)
    assert res.returncode == 0, f"case {case} failed (rc={res.returncode}):\n{res.stderr}"
