# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host tests for Apple S5L / Samsung S5P serial FIFO full and baudrate bounds."""
from pathlib import Path
import subprocess


def _build_and_run(tmp_path, extra_cflags=()):
    repo = Path(__file__).resolve().parents[3]
    src = (repo / 'drivers/serial/serial_s5p.c').read_text()
    start = src.index('enum {')
    end = src.index('static const struct dm_serial_ops s5p_serial_ops')
    production = src[start:end] + '\n#endif\n'

    harness = r'''
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef unsigned int uint;
typedef unsigned long ulong;

#define BIT(nr) (1U << (nr))
#define U32_MAX UINT32_MAX
#define __maybe_unused __attribute__((unused))
#define IS_ENABLED(x) 1
#define MAX_ERRNO 4095
#define IS_ERR_VALUE(x) ((unsigned long)(void *)(x) >= (unsigned long)-MAX_ERRNO)

union br_rest {
	unsigned short slot;
	unsigned char value;
};

struct s5p_uart {
	unsigned int ulcon;
	unsigned int ucon;
	unsigned int ufcon;
	unsigned int umcon;
	unsigned int utrstat;
	unsigned int uerstat;
	unsigned int ufstat;
	unsigned int umstat;
	unsigned int utxh;
	unsigned int urxh;
	unsigned int ubrdiv;
	union br_rest rest;
	unsigned char res3[0x3fd0];
};

static inline int s5p_uart_divslot(void)
{
	return 0;
}

struct clk {
	int id;
};

struct udevice {
	void *plat;
	ulong driver_data;
	void *addr;
	u32 reg_io_width;
	u8 port_id;
	int seq;
};

struct dm_serial_ops {
	int (*putc)(struct udevice *dev, const char ch);
	int (*pending)(struct udevice *dev, bool input);
	int (*getc)(struct udevice *dev);
	int (*setbrg)(struct udevice *dev, int baudrate);
};

static void *dev_get_plat(struct udevice *dev) { return dev->plat; }
static ulong dev_get_driver_data(struct udevice *dev) { return dev->driver_data; }
static void *dev_read_addr_ptr(struct udevice *dev) { return dev->addr; }
static u32 dev_read_u32_default(struct udevice *dev, const char *prop, u32 def)
{
	(void)prop;
	return dev->reg_io_width ? dev->reg_io_width : def;
}
static u8 dev_read_u8_default(struct udevice *dev, const char *prop, u8 def)
{
	(void)prop;
	return dev->port_id ? dev->port_id : def;
}
static int dev_seq(struct udevice *dev) { return dev->seq; }

static int mock_clk_get_ret;
static ulong mock_clk_rate;

static int clk_get_by_index(struct udevice *dev, int index, struct clk *clk)
{
	(void)dev;
	clk->id = index;
	return mock_clk_get_ret;
}

static ulong clk_get_rate(struct clk *clk)
{
	(void)clk;
	return mock_clk_rate;
}

static struct s5p_uart mmio_uart;
static u32 last_utxh_write;
static u32 last_ubrdiv_write;
static u32 last_ufrac_write;
static int ubrdiv_writes;

static u32 readl(const void *addr)
{
	u32 val = 0;

	memcpy(&val, addr, sizeof(val));
	return val;
}

static u8 readb(const void *addr)
{
	u8 val = 0;

	memcpy(&val, addr, sizeof(val));
	return val;
}

static void writel(u32 val, void *addr)
{
	if (addr == &mmio_uart.utxh)
		last_utxh_write = val;
	else if (addr == &mmio_uart.ubrdiv) {
		last_ubrdiv_write = val;
		ubrdiv_writes++;
	} else if (addr == &mmio_uart.rest.value)
		last_ufrac_write = val;
	memcpy(addr, &val, sizeof(val));
}

static void writew(u16 val, void *addr)
{
	memcpy(addr, &val, sizeof(val));
}

static void writeb(u8 val, void *addr)
{
	if (addr == &mmio_uart.utxh)
		last_utxh_write = val;
	else if (addr == &mmio_uart.rest.value)
		last_ufrac_write = val;
	memcpy(addr, &val, sizeof(val));
}

/* Production code from drivers/serial/serial_s5p.c */
''' + production + r'''

static void setup_dev(struct udevice *dev, struct s5p_serial_plat *plat,
		      ulong port_type, u32 width)
{
	memset(&mmio_uart, 0, sizeof(mmio_uart));
	memset(dev, 0, sizeof(*dev));
	memset(plat, 0, sizeof(*plat));
	last_utxh_write = 0;
	last_ubrdiv_write = 0;
	last_ufrac_write = 0;
	ubrdiv_writes = 0;
	mock_clk_get_ret = 0;
	mock_clk_rate = 24000000UL;

	dev->plat = plat;
	dev->driver_data = port_type;
	dev->addr = &mmio_uart;
	dev->reg_io_width = width;
	assert(s5p_serial_of_to_plat(dev) == 0);
}

static void test_rx_fifo_full_not_wedged(void)
{
	struct udevice dev;
	struct s5p_serial_plat plat;

	/* Apple S5L: 16-byte RX FIFO full sets BIT(8) and wraps count to 0. */
	setup_dev(&dev, &plat, PORT_S5L, 4);
	mmio_uart.ufstat = S5L_RX_FIFO_FULL;
	mmio_uart.urxh = 0x5a;
	assert(s5p_serial_pending(&dev, true) == 16);
	assert(s5p_serial_getc(&dev) == 0x5a);

	/* Samsung S5P: 256-byte RX FIFO full sets BIT(8) and wraps count to 0. */
	setup_dev(&dev, &plat, PORT_S5P, 1);
	mmio_uart.ufstat = S5P_RX_FIFO_FULL;
	mmio_uart.urxh = 0xa5;
	assert(s5p_serial_pending(&dev, true) == 256);
	assert(s5p_serial_getc(&dev) == 0xa5);
}

static void test_tx_fifo_full_pending(void)
{
	struct udevice dev;
	struct s5p_serial_plat plat;

	/* Apple S5L: TX FIFO full must report 16 pending bytes, not 0. */
	setup_dev(&dev, &plat, PORT_S5L, 4);
	mmio_uart.ufstat = S5L_TX_FIFO_FULL;
	assert(s5p_serial_pending(&dev, false) == 16);
	assert(s5p_serial_putc(&dev, 'X') == -EAGAIN);

	/* Samsung S5P: TX FIFO full must report 256 pending bytes, not 0. */
	setup_dev(&dev, &plat, PORT_S5P, 1);
	mmio_uart.ufstat = S5P_TX_FIFO_FULL;
	assert(s5p_serial_pending(&dev, false) == 256);
}

static void test_baudrate_and_clk_validation(void)
{
	struct udevice dev;
	struct s5p_serial_plat plat;

	setup_dev(&dev, &plat, PORT_S5L, 4);

	/* Valid Apple 24 MHz / 115200 baud: val=208 -> ubrdiv=12, ufrac=0. */
	assert(s5p_serial_setbrg(&dev, 115200) == 0);
	assert(ubrdiv_writes == 1);
	assert(last_ubrdiv_write == 12);
	assert(last_ufrac_write == 0);

	/* Zero and negative baudrates must fail cleanly without div-by-zero. */
	ubrdiv_writes = 0;
	assert(s5p_serial_setbrg(&dev, 0) == -EINVAL);
	assert(s5p_serial_setbrg(&dev, -115200) == -EINVAL);
	assert(ubrdiv_writes == 0);

	/* Error, zero, and >U32_MAX clock rates must not program UBRDIV. */
	mock_clk_rate = (ulong)-ENOSYS;
	assert(s5p_serial_setbrg(&dev, 115200) == -ENOSYS);
	mock_clk_rate = 0;
	assert(s5p_serial_setbrg(&dev, 115200) == -EINVAL);
	mock_clk_rate = (ulong)U32_MAX + 1UL;
	assert(s5p_serial_setbrg(&dev, 115200) == -EINVAL);
	assert(ubrdiv_writes == 0);

	/* Clock too slow for requested baudrate (val < 16) must not underflow UBRDIV to 0xffffffff. */
	mock_clk_rate = 1000000UL;
	assert(s5p_serial_setbrg(&dev, 115200) == -EINVAL);
	assert(ubrdiv_writes == 0);

	/* Boundary val == 16 (24 MHz / 1.5 Mbaud) is valid: ubrdiv=0, ufrac=0. */
	mock_clk_rate = 24000000UL;
	assert(s5p_serial_setbrg(&dev, 1500000) == 0);
	assert(ubrdiv_writes == 1);
	assert(last_ubrdiv_write == 0);
}

static void test_putc_no_sign_extension(void)
{
	struct udevice dev;
	struct s5p_serial_plat plat;

	setup_dev(&dev, &plat, PORT_S5L, 4);
	assert(s5p_serial_putc(&dev, (char)0x80) == 0);
	assert(last_utxh_write == 0x80U);
	assert(s5p_serial_putc(&dev, (char)0xff) == 0);
	assert(last_utxh_write == 0xffU);
}

static void test_reg_io_width_validation(void)
{
	struct udevice dev;
	struct s5p_serial_plat plat;

	memset(&dev, 0, sizeof(dev));
	memset(&plat, 0, sizeof(plat));
	dev.plat = &plat;
	dev.driver_data = PORT_S5L;
	dev.addr = &mmio_uart;

	/* Truncating 0x104 to u8 would silently look like width 4; reject it. */
	dev.reg_io_width = 0x104;
	assert(s5p_serial_of_to_plat(&dev) == -EINVAL);
	dev.reg_io_width = 2;
	assert(s5p_serial_of_to_plat(&dev) == -EINVAL);
	dev.reg_io_width = 4;
	assert(s5p_serial_of_to_plat(&dev) == 0);
	assert(plat.reg_width == 4);
}

int main(int argc, char **argv)
{
	if (argc != 2)
		return 2;
	if (!strcmp(argv[1], "rx_full"))
		test_rx_fifo_full_not_wedged();
	else if (!strcmp(argv[1], "tx_full"))
		test_tx_fifo_full_pending();
	else if (!strcmp(argv[1], "baud_clk"))
		test_baudrate_and_clk_validation();
	else if (!strcmp(argv[1], "putc_sign"))
		test_putc_no_sign_extension();
	else if (!strcmp(argv[1], "reg_width"))
		test_reg_io_width_validation();
	else
		return 2;
	return 0;
}
'''
    c_file = tmp_path / 'test_serial_s5p.c'
    bin_file = tmp_path / 'test_serial_s5p'
    c_file.write_text(harness)
    cmd = [
        'cc', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
        '-Wno-unused-function', '-fsigned-char',
        '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
        *extra_cflags,
        str(c_file), '-o', str(bin_file),
    ]
    subprocess.run(cmd, check=True)
    return bin_file


def test_serial_s5p_rx_fifo_full(tmp_path):
    bin_file = _build_and_run(tmp_path)
    subprocess.run([str(bin_file), 'rx_full'], check=True)


def test_serial_s5p_tx_fifo_full(tmp_path):
    bin_file = _build_and_run(tmp_path)
    subprocess.run([str(bin_file), 'tx_full'], check=True)


def test_serial_s5p_baud_and_clk(tmp_path):
    bin_file = _build_and_run(tmp_path)
    subprocess.run([str(bin_file), 'baud_clk'], check=True)


def test_serial_s5p_putc_sign_extension(tmp_path):
    bin_file = _build_and_run(tmp_path)
    subprocess.run([str(bin_file), 'putc_sign'], check=True)


def test_serial_s5p_reg_io_width(tmp_path):
    bin_file = _build_and_run(tmp_path)
    subprocess.run([str(bin_file), 'reg_width'], check=True)
