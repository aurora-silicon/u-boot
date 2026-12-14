// SPDX-License-Identifier: GPL-2.0+
/*
 * Copyright (C) 2021 Mark Kettenis <kettenis@openbsd.org>
 */

#include <dm.h>
#include <mailbox-uclass.h>
#include <asm/io.h>
#include <linux/apple-mailbox.h>
#include <linux/bitops.h>
#include <linux/delay.h>
#include <linux/iopoll.h>

#define REG_A2I_STAT	0x110
#define  REG_A2I_STAT_EMPTY	BIT(17)
#define  REG_A2I_STAT_FULL	BIT(16)
#define REG_I2A_STAT	0x114
#define  REG_I2A_STAT_EMPTY	BIT(17)
#define  REG_I2A_STAT_FULL	BIT(16)
#define REG_A2I_MSG0	0x800
#define REG_A2I_MSG1	0x808
#define REG_I2A_MSG0	0x830
#define REG_I2A_MSG1	0x838

/*
 * T8152 post-office mailbox: counted FIFOs sharing a status register and
 * transferring each 128-bit message with a single paired load/store.
 */
#define REG_FIFO_I2A_MSG0	0x00
#define REG_FIFO_I2A_MSG1	0x08
#define REG_FIFO_A2I_MSG0	0x10
#define REG_FIFO_A2I_MSG1	0x18
#define REG_FIFO_STAT		0x20
#define  REG_FIFO_STAT_RX_COUNT	GENMASK(3, 0)
#define  REG_FIFO_STAT_TX_FREE	GENMASK(11, 8)

/* How long the coprocessor may leave the A2I FIFO full */
#define APPLE_MBOX_TX_TIMEOUT_US	1000000

struct apple_mbox_priv {
	void *base;
	bool counted_fifo;
};

static int apple_mbox_of_xlate(struct mbox_chan *chan,
			       struct ofnode_phandle_args *args)
{
	if (args->args_count != 0)
		return -EINVAL;

	return 0;
}

static int apple_mbox_send(struct mbox_chan *chan, const void *data)
{
	struct apple_mbox_priv *priv = dev_get_priv(chan->dev);
	const struct apple_mbox_msg *msg = data;
	u32 stat;
	int ret;

	if (!msg)
		return -EINVAL;

	if (priv->counted_fifo) {
		ret = readl_poll_sleep_timeout(priv->base + REG_FIFO_STAT, stat,
					       stat & REG_FIFO_STAT_TX_FREE, 1,
					       APPLE_MBOX_TX_TIMEOUT_US);
		if (ret)
			return ret;

#ifdef CONFIG_ARM64
		{
			u64 low = (u64)cpu_to_le64(msg->msg0);
			u64 high = (u64)cpu_to_le64((u64)msg->msg1);

			wmb();
			asm volatile("stp %0, %1, [%2]"
				     :
				     : "r"(low), "r"(high),
				       "r"(priv->base + REG_FIFO_A2I_MSG0)
				     : "memory");
		}
#else
		writeq(msg->msg0, priv->base + REG_FIFO_A2I_MSG0);
		writeq(msg->msg1, priv->base + REG_FIFO_A2I_MSG1);
#endif
		return 0;
	}

	/*
	 * Wait for room in the A2I FIFO before writing, but not forever: a
	 * coprocessor that has stopped taking messages must neither be
	 * overwritten while full nor hang its caller.
	 */
	ret = readl_poll_sleep_timeout(priv->base + REG_A2I_STAT, stat,
				       !(stat & REG_A2I_STAT_FULL), 1,
				       APPLE_MBOX_TX_TIMEOUT_US);
	if (ret)
		return ret;

	writeq(msg->msg0, priv->base + REG_A2I_MSG0);
	writeq(msg->msg1, priv->base + REG_A2I_MSG1);
	return 0;
}

static int apple_mbox_recv(struct mbox_chan *chan, void *data)
{
	struct apple_mbox_priv *priv = dev_get_priv(chan->dev);
	struct apple_mbox_msg *msg = data;

	if (!msg)
		return -EINVAL;

	if (priv->counted_fifo) {
		if (!(readl(priv->base + REG_FIFO_STAT) & REG_FIFO_STAT_RX_COUNT))
			return -ENODATA;

#ifdef CONFIG_ARM64
		{
			u64 low, high;

			asm volatile("ldp %0, %1, [%2]"
				     : "=&r"(low), "=&r"(high)
				     : "r"(priv->base + REG_FIFO_I2A_MSG0)
				     : "memory");
			rmb();
			msg->msg0 = le64_to_cpu(low);
			msg->msg1 = (u32)le64_to_cpu(high);
		}
#else
		msg->msg0 = readq(priv->base + REG_FIFO_I2A_MSG0);
		msg->msg1 = readq(priv->base + REG_FIFO_I2A_MSG1);
#endif
		return 0;
	}

	if (readl(priv->base + REG_I2A_STAT) & REG_I2A_STAT_EMPTY)
		return -ENODATA;

	msg->msg0 = readq(priv->base + REG_I2A_MSG0);
	msg->msg1 = readq(priv->base + REG_I2A_MSG1);
	return 0;
}

static const struct mbox_ops apple_mbox_ops = {
	.of_xlate = apple_mbox_of_xlate,
	.send = apple_mbox_send,
	.recv = apple_mbox_recv,
};

static int apple_mbox_probe(struct udevice *dev)
{
	struct apple_mbox_priv *priv = dev_get_priv(dev);
	fdt_size_t size, min_size;

	priv->counted_fifo = dev_get_driver_data(dev) != 0;
	min_size = priv->counted_fifo ? (REG_FIFO_STAT + sizeof(u32)) :
					(REG_I2A_MSG1 + sizeof(u64));

	priv->base = dev_read_addr_size_index_ptr(dev, 0, &size);
	if (!priv->base || ((uintptr_t)priv->base & (sizeof(u64) - 1)) ||
	    size < min_size)
		return -EINVAL;

	return 0;
}

static const struct udevice_id apple_mbox_of_match[] = {
	{ .compatible = "apple,asc-mailbox-v4", .data = 0 },
	{ .compatible = "apple,t8152-ans-mailbox", .data = 1 },
	{ .compatible = "apple,t8152-smc-mailbox", .data = 1 },
	{ .compatible = "apple,t8152-ascwrap-v8-mailbox", .data = 1 },
	{ /* sentinel */ }
};

U_BOOT_DRIVER(apple_mbox) = {
	.name = "apple-mbox",
	.id = UCLASS_MAILBOX,
	.of_match = apple_mbox_of_match,
	.probe = apple_mbox_probe,
	.priv_auto = sizeof(struct apple_mbox_priv),
	.ops = &apple_mbox_ops,
};
