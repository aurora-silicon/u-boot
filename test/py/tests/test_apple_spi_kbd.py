# SPDX-License-Identifier: GPL-2.0+
"""Host ASan/UBSan tests for drivers/input/apple_spi_kbd.c."""

from pathlib import Path
import subprocess
import pytest


STUB_HEADERS = {
    "dm.h": r"""
#ifndef _STUB_DM_H
#define _STUB_DM_H
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef unsigned long ulong;

enum {
	UCLASS_KEYBOARD = 1,
};

struct udevice_id {
	const char *compatible;
};

struct udevice {
	void *priv;
	void *uclass_priv;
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

static inline void *dev_get_priv(const struct udevice *dev) { return dev->priv; }
static inline void *dev_get_uclass_priv(const struct udevice *dev) { return dev->uclass_priv; }
#endif
""",
    "asm/byteorder.h": r"""
#ifndef _STUB_ASM_BYTEORDER_H
#define _STUB_ASM_BYTEORDER_H
#include <stdint.h>
static inline uint16_t le16_to_cpu(uint16_t v)
{
#if __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
	return __builtin_bswap16(v);
#else
	return v;
#endif
}
#endif
""",
    "input.h": r"""
#ifndef _STUB_INPUT_H
#define _STUB_INPUT_H
#include <dm.h>
struct stdio_dev {
	char name[32];
};
struct input_config {
	struct udevice *dev;
	int (*read_keys)(struct input_config *config);
};
int input_add_tables(struct input_config *config, bool german);
int input_stdio_register(struct stdio_dev *dev);
#endif
""",
    "keyboard.h": r"""
#ifndef _STUB_KEYBOARD_H
#define _STUB_KEYBOARD_H
#include <input.h>
struct keyboard_priv {
	struct stdio_dev sdev;
	struct input_config input;
};
struct keyboard_ops {
	int dummy;
};
#endif
""",
    "spi.h": r"""
#ifndef _STUB_SPI_H
#define _STUB_SPI_H
#include <dm.h>
#define SPI_XFER_BEGIN	0x01
#define SPI_XFER_END	0x02
int dm_spi_claim_bus(struct udevice *dev);
void dm_spi_release_bus(struct udevice *dev);
int dm_spi_xfer(struct udevice *dev, unsigned int bitlen, const void *dout,
		void *din, unsigned long flags);
#endif
""",
    "stdio_dev.h": r"""
#ifndef _STUB_STDIO_DEV_H
#define _STUB_STDIO_DEV_H
#include <input.h>
#endif
""",
    "asm-generic/gpio.h": r"""
#ifndef _STUB_GPIO_H
#define _STUB_GPIO_H
#include <dm.h>
#define GPIOD_IS_OUT	0x01
struct gpio_desc {
	struct udevice *dev;
	unsigned int offset;
	bool requested;
};
int gpio_request_by_name(struct udevice *dev, const char *list_name, int index,
			 struct gpio_desc *desc, int flags);
int dm_gpio_set_value(const struct gpio_desc *desc, int value);
int dm_gpio_free(struct udevice *dev, struct gpio_desc *desc);
#endif
""",
    "linux/delay.h": r"""
#ifndef _STUB_DELAY_H
#define _STUB_DELAY_H
static inline void udelay(unsigned long us) { (void)us; }
#endif
""",
    "linux/input.h": r"""
#ifndef _STUB_LINUX_INPUT_H
#define _STUB_LINUX_INPUT_H
#endif
""",
}

HARNESS_C = r"""
#include <assert.h>
#include <dm.h>
#include <keyboard.h>
#include <spi.h>
#include <asm-generic/gpio.h>
#include "apple_kbd.h"

static uint8_t mock_rx_packet[256];
static int mock_handle_calls;
static size_t mock_handle_last_size;
static volatile uint8_t mock_sink;

static int mock_gpio_req_ret;
static int mock_gpio_val;
static int mock_gpio_free_calls;
static int mock_add_tables_ret;
static int mock_add_tables_calls;
static int mock_stdio_reg_ret;
static int mock_stdio_reg_calls;

int dm_spi_claim_bus(struct udevice *dev)
{
	(void)dev;
	return 0;
}

void dm_spi_release_bus(struct udevice *dev)
{
	(void)dev;
}

int dm_spi_xfer(struct udevice *dev, unsigned int bitlen, const void *dout,
		void *din, unsigned long flags)
{
	(void)dev;
	(void)dout;
	(void)flags;
	if (din && bitlen == sizeof(mock_rx_packet) * 8)
		memcpy(din, mock_rx_packet, sizeof(mock_rx_packet));
	return 0;
}

int gpio_request_by_name(struct udevice *dev, const char *list_name, int index,
			 struct gpio_desc *desc, int flags)
{
	(void)list_name;
	(void)index;
	(void)flags;
	if (mock_gpio_req_ret < 0)
		return mock_gpio_req_ret;
	desc->dev = dev;
	desc->offset = 1;
	desc->requested = true;
	return 0;
}

int dm_gpio_set_value(const struct gpio_desc *desc, int value)
{
	(void)desc;
	mock_gpio_val = value;
	return 0;
}

int dm_gpio_free(struct udevice *dev, struct gpio_desc *desc)
{
	(void)dev;
	mock_gpio_free_calls++;
	desc->requested = false;
	return 0;
}

int input_add_tables(struct input_config *config, bool german)
{
	(void)config;
	(void)german;
	mock_add_tables_calls++;
	return mock_add_tables_ret;
}

int input_stdio_register(struct stdio_dev *dev)
{
	(void)dev;
	mock_stdio_reg_calls++;
	return mock_stdio_reg_ret;
}

int apple_kbd_handle_report(struct input_config *input,
			    struct apple_kbd_priv *priv,
			    void *data, size_t size)
{
	const uint8_t *p = data;
	uint8_t acc = 0;

	(void)input;
	(void)priv;
	mock_handle_calls++;
	mock_handle_last_size = size;
	/* Touch every advertised byte so ASan catches any out-of-bounds length. */
	for (size_t i = 0; i < size; i++)
		acc ^= p[i];
	mock_sink = acc;
	return size >= sizeof(struct apple_kbd_report) ? 1 : -1;
}

#include "drivers/input/apple_spi_kbd.c"

static void reset_mocks(void)
{
	memset(mock_rx_packet, 0, sizeof(mock_rx_packet));
	mock_handle_calls = 0;
	mock_handle_last_size = 0;
	mock_gpio_req_ret = 0;
	mock_gpio_val = -1;
	mock_gpio_free_calls = 0;
	mock_add_tables_ret = 0;
	mock_add_tables_calls = 0;
	mock_stdio_reg_ret = 0;
	mock_stdio_reg_calls = 0;
}

static void put_le16(uint8_t *dst, uint16_t v)
{
	dst[0] = (uint8_t)(v & 0xff);
	dst[1] = (uint8_t)(v >> 8);
}

static void build_packet(uint16_t offset, uint16_t remaining, uint16_t pkt_len,
			 uint16_t cmdlen)
{
	struct apple_spi_kbd_packet *pkt =
		(struct apple_spi_kbd_packet *)mock_rx_packet;
	struct apple_spi_kbd_msg *msg =
		(struct apple_spi_kbd_msg *)pkt->data;

	memset(mock_rx_packet, 0, sizeof(mock_rx_packet));
	pkt->flags = PACKET_READ;
	pkt->device = KBD_DEVICE;
	put_le16((uint8_t *)&pkt->offset, offset);
	put_le16((uint8_t *)&pkt->remaining, remaining);
	put_le16((uint8_t *)&pkt->len, pkt_len);
	msg->type = MSG_REPORT;
	msg->device = KBD_DEVICE;
	put_le16((uint8_t *)&msg->cmdlen, cmdlen);
	msg->data[0] = 0x01; /* KBD_REPORTID */
}

static int run_check(void)
{
	struct apple_spi_kbd_priv priv;
	struct keyboard_priv uc_priv;
	struct udevice dev = { .priv = &priv, .uclass_priv = &uc_priv };

	memset(&priv, 0, sizeof(priv));
	memset(&uc_priv, 0, sizeof(uc_priv));
	uc_priv.input.dev = &dev;
	return apple_spi_kbd_check(&uc_priv.input);
}

static int test_valid_report(void)
{
	reset_mocks();
	/* Typical 10-byte keyboard report with 2-byte trailing message CRC */
	build_packet(0, 0, sizeof(struct apple_spi_kbd_msg) + 10 + 2, 10);
	int ret = run_check();
	if (ret != 1 || mock_handle_calls != 1 || mock_handle_last_size != 10) {
		fprintf(stderr, "valid(crc): ret=%d calls=%d size=%zu\n",
			ret, mock_handle_calls, mock_handle_last_size);
		return 1;
	}

	/* Exact-fit maximum single-packet payload (238 bytes) */
	reset_mocks();
	build_packet(0, 0, sizeof(((struct apple_spi_kbd_packet *)0)->data),
		     sizeof(((struct apple_spi_kbd_packet *)0)->data) -
		     sizeof(struct apple_spi_kbd_msg));
	ret = run_check();
	if (ret != 1 || mock_handle_calls != 1 || mock_handle_last_size != 238) {
		fprintf(stderr, "valid(max): ret=%d calls=%d size=%zu\n",
			ret, mock_handle_calls, mock_handle_last_size);
		return 1;
	}
	return 0;
}

static int test_oversized_cmdlen(void)
{
	/* 1 byte past packet.data payload capacity (239 > 238) */
	reset_mocks();
	build_packet(0, 0, sizeof(((struct apple_spi_kbd_packet *)0)->data), 239);
	int ret = run_check();
	if (ret != 0 || mock_handle_calls != 0) {
		fprintf(stderr, "cmdlen=239: ret=%d calls=%d size=%zu\n",
			ret, mock_handle_calls, mock_handle_last_size);
		return 1;
	}

	/* Maximum u16 cmdlen (65535) must not read past the 256-byte stack packet */
	reset_mocks();
	build_packet(0, 0, sizeof(((struct apple_spi_kbd_packet *)0)->data), 65535);
	ret = run_check();
	if (ret != 0 || mock_handle_calls != 0) {
		fprintf(stderr, "cmdlen=65535: ret=%d calls=%d size=%zu\n",
			ret, mock_handle_calls, mock_handle_last_size);
		return 1;
	}
	return 0;
}

static int test_packet_len_and_truncation(void)
{
	/* packet.len smaller than message header */
	reset_mocks();
	build_packet(0, 0, 4, 10);
	int ret = run_check();
	if (ret != 0 || mock_handle_calls != 0) {
		fprintf(stderr, "len=4: ret=%d calls=%d\n", ret, mock_handle_calls);
		return 1;
	}

	/* packet.len larger than packet.data (246) */
	reset_mocks();
	build_packet(0, 0, 300, 10);
	ret = run_check();
	if (ret != 0 || mock_handle_calls != 0) {
		fprintf(stderr, "len=300: ret=%d calls=%d\n", ret, mock_handle_calls);
		return 1;
	}

	/* packet.len covers header + 4 bytes, but cmdlen claims 10 bytes */
	reset_mocks();
	build_packet(0, 0, sizeof(struct apple_spi_kbd_msg) + 4, 10);
	ret = run_check();
	if (ret != 0 || mock_handle_calls != 0) {
		fprintf(stderr, "truncated: ret=%d calls=%d\n", ret, mock_handle_calls);
		return 1;
	}
	return 0;
}

static int test_nonzero_offset(void)
{
	/* Continuation fragment (offset != 0) does not begin with a msg header */
	reset_mocks();
	build_packet(246, 0, sizeof(struct apple_spi_kbd_msg) + 10, 10);
	int ret = run_check();
	if (ret != 0 || mock_handle_calls != 0) {
		fprintf(stderr, "offset=246: ret=%d calls=%d\n", ret, mock_handle_calls);
		return 1;
	}
	return 0;
}

static int test_probe_cleanup(void)
{
	struct apple_spi_kbd_priv priv;
	struct keyboard_priv uc_priv;
	struct udevice dev = { .priv = &priv, .uclass_priv = &uc_priv };
	int ret;

	/* input_add_tables() failure must abort probe and release GPIO */
	reset_mocks();
	memset(&priv, 0, sizeof(priv));
	memset(&uc_priv, 0, sizeof(uc_priv));
	mock_add_tables_ret = -ENOMEM;
	ret = apple_spi_kbd_probe(&dev);
	if (ret != -ENOMEM || mock_stdio_reg_calls != 0 ||
	    mock_gpio_val != 0 || mock_gpio_free_calls != 1) {
		fprintf(stderr, "add_tables_fail: ret=%d stdio=%d gpio_val=%d free=%d\n",
			ret, mock_stdio_reg_calls, mock_gpio_val, mock_gpio_free_calls);
		return 1;
	}

	/* input_stdio_register() failure must deassert and release GPIO */
	reset_mocks();
	memset(&priv, 0, sizeof(priv));
	memset(&uc_priv, 0, sizeof(uc_priv));
	mock_stdio_reg_ret = -EIO;
	ret = apple_spi_kbd_probe(&dev);
	if (ret != -EIO || mock_gpio_val != 0 || mock_gpio_free_calls != 1) {
		fprintf(stderr, "stdio_fail: ret=%d gpio_val=%d free=%d\n",
			ret, mock_gpio_val, mock_gpio_free_calls);
		return 1;
	}

	/* Happy path leaves GPIO asserted and allocated */
	reset_mocks();
	memset(&priv, 0, sizeof(priv));
	memset(&uc_priv, 0, sizeof(uc_priv));
	ret = apple_spi_kbd_probe(&dev);
	if (ret != 0 || mock_gpio_val != 1 || mock_gpio_free_calls != 0) {
		fprintf(stderr, "probe_ok: ret=%d gpio_val=%d free=%d\n",
			ret, mock_gpio_val, mock_gpio_free_calls);
		return 1;
	}
	return 0;
}

int main(int argc, char **argv)
{
	if (argc != 2)
		return 2;
	if (!strcmp(argv[1], "valid_report"))
		return test_valid_report();
	if (!strcmp(argv[1], "oversized_cmdlen"))
		return test_oversized_cmdlen();
	if (!strcmp(argv[1], "packet_len_and_truncation"))
		return test_packet_len_and_truncation();
	if (!strcmp(argv[1], "nonzero_offset"))
		return test_nonzero_offset();
	if (!strcmp(argv[1], "probe_cleanup"))
		return test_probe_cleanup();
	return 2;
}
"""


@pytest.fixture(scope="module")
def harness_bin(tmp_path_factory):
    root = Path(__file__).resolve().parents[3]
    build = tmp_path_factory.mktemp("apple_spi_kbd")
    inc = build / "inc"
    for rel, content in STUB_HEADERS.items():
        path = inc / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    src = build / "harness.c"
    src.write_text(HARNESS_C)
    exe = build / "harness"
    subprocess.run(
        [
            "gcc",
            "-O1",
            "-g",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            f"-I{inc}",
            f"-I{root / 'drivers/input'}",
            f"-I{root}",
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
        "valid_report",
        "oversized_cmdlen",
        "packet_len_and_truncation",
        "nonzero_offset",
        "probe_cleanup",
    ],
)
def test_apple_spi_kbd(harness_bin, case):
    res = subprocess.run([str(harness_bin), case], capture_output=True, text=True)
    assert res.returncode == 0, (
        f"case {case} failed (rc={res.returncode}):\n"
        f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    )
