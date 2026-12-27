// SPDX-License-Identifier: MIT AND GPL-2.0-only
/*
 * Apple SPMI controller, the register layouts of the T8142 generation
 * (apple,t8142-spmi: also T8152) and of the M4 Pro and M4 Max
 * (apple,t6041-spmi: also T6040). One command at a time through the command
 * and reply FIFOs, polled.
 *
 * Ported from aura's src/spmi.c.
 */

#include <dm.h>
#include <errno.h>
#include <uthread.h>
#include <asm/io.h>
#include <linux/bitfield.h>
#include <linux/bitops.h>
#include <linux/delay.h>
#include <spmi/spmi.h>
#include <spmi/spmi-apple.h>

#define  SPMI_CMD_EXTRA		GENMASK(31, 16)
#define  SPMI_CMD_ACTIVE	BIT(15)
#define  SPMI_CMD_ADDR		GENMASK(14, 8)
#define  SPMI_CMD_OPCODE	GENMASK(7, 0)
#define  SPMI_REPLY_PARITY	GENMASK(31, 16)
#define  SPMI_REPLY_ACK		BIT(15)
#define  SPMI_REPLY_ADDR	GENMASK(14, 8)
#define  SPMI_REPLY_OPCODE	GENMASK(7, 0)

#define SPMI_OPC_WAKEUP		0x13
#define SPMI_OPC_EXT_WRITE	0x00
#define SPMI_OPC_EXT_READ	0x20
#define SPMI_OPC_EXT_WRITEL	0x30
#define SPMI_OPC_EXT_READL	0x38
#define SPMI_OPC_ZERO_WRITE	0x80

#define SPMI_REPLY_POLL_US	10
#define SPMI_REPLY_POLLS	1000

/* The layouts differ only in these; T6041 has that of the older chips. */
struct apple_spmi_regs {
	u32 status;
	u32 cmd;
	u32 reply;
	u32 rx_empty;
	u32 tx_empty;
};

static const struct apple_spmi_regs apple_spmi_t6041 = {
	.status = 0x0,
	.cmd = 0x4,
	.reply = 0x8,
	.rx_empty = BIT(24),
	.tx_empty = BIT(8),
};

static const struct apple_spmi_regs apple_spmi_t8142 = {
	.status = 0x200,
	.cmd = 0x210,
	.reply = 0x220,
	.rx_empty = BIT(30),
	.tx_empty = BIT(14),
};

struct apple_spmi_priv {
	void __iomem *base;
	const struct apple_spmi_regs *regs;
	struct uthread_mutex lock;	/* one command and its reply */
};

static int apple_spmi_xfer(struct apple_spmi_priv *priv, u8 sid, u8 opc,
			   u16 extra, const u8 *in, size_t len_in, u8 *out,
			   size_t len_out)
{
	const struct apple_spmi_regs *regs = priv->regs;
	size_t i, j;
	u32 status, reply, data;

	if (sid > 0xf || len_out > 16)
		return -EINVAL;

	/* A command or a reply left in the FIFOs is somebody else's. */
	status = readl(priv->base + regs->status);
	if (!(status & regs->tx_empty) || !(status & regs->rx_empty))
		return -EBUSY;

	writel(FIELD_PREP(SPMI_CMD_EXTRA, extra) | SPMI_CMD_ACTIVE |
	       FIELD_PREP(SPMI_CMD_ADDR, sid) | FIELD_PREP(SPMI_CMD_OPCODE, opc),
	       priv->base + regs->cmd);
	for (i = 0; i < len_in;) {
		data = 0;
		for (j = 0; j < 4 && i < len_in; j++)
			data |= (u32)in[i++] << (j * 8);
		writel(data, priv->base + regs->cmd);
	}

	for (i = 0; readl(priv->base + regs->status) & regs->rx_empty; i++) {
		if (i >= SPMI_REPLY_POLLS)
			return -ETIMEDOUT;
		udelay(SPMI_REPLY_POLL_US);
	}
	reply = readl(priv->base + regs->reply);
	if (FIELD_GET(SPMI_REPLY_OPCODE, reply) != opc ||
	    FIELD_GET(SPMI_REPLY_ADDR, reply) != sid)
		return -EIO;

	for (i = 0; i < len_out;) {
		if (readl(priv->base + regs->status) & regs->rx_empty)
			return -EIO;
		data = readl(priv->base + regs->reply);
		for (j = 0; j < 4 && i < len_out; j++)
			out[i++] = data >> (j * 8);
	}

	/* One parity bit per byte read; a command without data is acked. */
	if (FIELD_GET(SPMI_REPLY_PARITY, reply) != BIT(len_out) - 1)
		return -EIO;
	if (!len_out && !(reply & SPMI_REPLY_ACK))
		return -EIO;

	return 0;
}

/*
 * The USB buses are scanned in parallel, and the port controllers behind them
 * share this bus: udelay() lets the other scans run while a reply is awaited.
 */
static int apple_spmi_cmd(struct udevice *bus, u8 sid, u8 opc, u16 extra,
			  const u8 *in, size_t len_in, u8 *out, size_t len_out)
{
	struct apple_spmi_priv *priv = dev_get_priv(bus);
	int ret;

	ret = uthread_mutex_lock(&priv->lock);
	if (ret)
		return ret;
	ret = apple_spmi_xfer(priv, sid, opc, extra, in, len_in, out, len_out);
	uthread_mutex_unlock(&priv->lock);

	return ret;
}

int apple_spmi_wakeup(struct udevice *bus, u8 sid)
{
	return apple_spmi_cmd(bus, sid, SPMI_OPC_WAKEUP, 0, NULL, 0, NULL, 0);
}

int apple_spmi_zero_write(struct udevice *bus, u8 sid, u8 value)
{
	if (value > 0x7f)
		return -EINVAL;

	return apple_spmi_cmd(bus, sid, SPMI_OPC_ZERO_WRITE | value, value << 8,
			      NULL, 0, NULL, 0);
}

int apple_spmi_ext_read(struct udevice *bus, u8 sid, u8 reg, u8 *buf, size_t len)
{
	if (len < 1 || len > 16)
		return -EINVAL;

	return apple_spmi_cmd(bus, sid, SPMI_OPC_EXT_READ | (len - 1), reg,
			      NULL, 0, buf, len);
}

int apple_spmi_ext_write(struct udevice *bus, u8 sid, u8 reg, const u8 *buf,
			 size_t len)
{
	if (len < 1 || len > 16)
		return -EINVAL;

	return apple_spmi_cmd(bus, sid, SPMI_OPC_EXT_WRITE | (len - 1), reg,
			      buf, len, NULL, 0);
}

/* The uclass's byte registers: peripheral and register form the long address. */
static int apple_spmi_read(struct udevice *bus, int usid, int pid, int reg)
{
	u8 val;
	int ret;

	ret = apple_spmi_cmd(bus, usid, SPMI_OPC_EXT_READL, (pid << 8) | reg,
			     NULL, 0, &val, 1);

	return ret ? ret : val;
}

static int apple_spmi_write(struct udevice *bus, int usid, int pid, int reg,
			    u8 value)
{
	return apple_spmi_cmd(bus, usid, SPMI_OPC_EXT_WRITEL, (pid << 8) | reg,
			      &value, 1, NULL, 0);
}

static const struct dm_spmi_ops apple_spmi_ops = {
	.read = apple_spmi_read,
	.write = apple_spmi_write,
};

static int apple_spmi_probe(struct udevice *dev)
{
	struct apple_spmi_priv *priv = dev_get_priv(dev);

	priv->base = dev_read_addr_ptr(dev);
	priv->regs = (void *)dev_get_driver_data(dev);

	return priv->base ? 0 : -EINVAL;
}

static const struct udevice_id apple_spmi_ids[] = {
	{ .compatible = "apple,t8142-spmi", .data = (ulong)&apple_spmi_t8142 },
	{ .compatible = "apple,t6041-spmi", .data = (ulong)&apple_spmi_t6041 },
	{ }
};

U_BOOT_DRIVER(apple_spmi) = {
	.name = "apple-spmi",
	.id = UCLASS_SPMI,
	.of_match = apple_spmi_ids,
	.probe = apple_spmi_probe,
	.ops = &apple_spmi_ops,
	.priv_auto = sizeof(struct apple_spmi_priv),
};
