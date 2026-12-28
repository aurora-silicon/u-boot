// SPDX-License-Identifier: GPL-2.0+ OR MIT
/*
 * Built-in keyboard of T8152 (M6) laptops.
 *
 * The MTP coprocessor carries the DockChannel HID frames of apple_mtp_kbd.c,
 * but through rings in memory and RTKit endpoint 0x20 (SCMMailbox), with no
 * FIFO and no separate helper node.
 *
 * Its firmware crashes when it is started a second time, so the session is
 * never stopped: the OS takes it over running. Everything the firmware and the
 * OS need lives in one zone of memory, described in the OS device tree.
 *
 * Framing and mailbox protocol are derived from Linux
 * drivers/hid/dockchannel-hid/, Copyright The Asahi Linux Contributors,
 * licensed GPL-2.0 OR MIT, and used under the MIT licence.
 */

#include <cpu_func.h>
#include <dm.h>
#include <dm/device-internal.h>
#include <dm/device_compat.h>
#include <dm/lists.h>
#include <dm/uclass-internal.h>
#include <keyboard.h>
#include <lmb.h>
#include <mailbox.h>
#include <stdio_dev.h>
#include <time.h>
#include <vsprintf.h>
#include <asm/arch/dart.h>
#include <asm/arch/rtkit.h>
#include <asm/io.h>
#include <asm/system.h>
#include <asm/unaligned.h>
#include <linux/delay.h>
#include <linux/libfdt.h>
#include <linux/sizes.h>
#include "apple_kbd.h"

#define ASC_CPU_CTRL		0x44
#define ASC_CPU_CTRL_RUN	BIT(4)

#define SCM_EP			0x20
#define SCM_INIT_RX_IMM		0xa0
#define SCM_INIT_RX_OPP		0xa1
#define SCM_INIT_TX		0xb0
#define SCM_ENABLE		0xfd
#define SCM_ENABLE_ACK		0xfe
#define SCM_START		0xff
#define SCM_TX_DOORBELL		0x02
#define SCM_ENABLE_TIMEOUT_MS	1000
#define SCM_SETTLE_MS		50

/* A ring is a producer and a consumer offset, then the data. */
#define RING_HDR		8

#define DCHID_CHANNEL_CMD	0x11
#define DCHID_CHANNEL_REPORT	0x12
#define DCHID_CHANNEL_REPORT_TS	0x14
#define DCHID_TS_SIZE		8
#define DCHID_FLAGS_GROUP	(3 << 6)
#define DCHID_FLAGS_FEATURE_SET	(2 << 6)
#define DCHID_IFACE_COMM	0
#define DCHID_EVENT_INIT	0xf0
#define DCHID_EVENT_READY	0xf1
#define DCHID_CMD_ENABLE_IFACE	0xb4
#define DCHID_MAX_PKT		(8 + 0xffff + 4)

/* An enable sent while interfaces are still being announced has no effect. */
#define MTP_ENUM_QUIET_MS	50
#define MTP_STARTUP_WAIT_MS	1000

/*
 * The zone. All of it lies in one 32 MiB block, so one DART leaf table maps
 * it. The device sees everything from ZONE_DMA on, at its physical address.
 */
#define ZONE_SIZE		SZ_8M
#define ZONE_TABLES		0x000000
#define ZONE_STARTUP		0x010000
#define ZONE_STARTUP_SIZE	SZ_64K
#define ZONE_DMA		0x200000
#define ZONE_RX_IMM		0x200000
#define ZONE_TX			0x400000
#define ZONE_RX_OPP		0x600000
#define ZONE_RTKIT		0x610000
#define RX_IMM_SIZE		SZ_2M
#define TX_SIZE			SZ_2M
#define RX_OPP_SIZE		SZ_4K

#define SCM_HANDOFF		"mtp-scm-live-v1"

/* The parts of the zone as the OS sees them, in memory-region order. */
static const struct {
	const char *name;
	u32 offset, size;
	bool dma;
} zone_parts[] = {
	{ "tables", ZONE_TABLES, APPLE_DART_RETAINED_TABLES, false },
	{ "startup", ZONE_STARTUP, ZONE_STARTUP_SIZE, false },
	{ "rx-immediate", ZONE_RX_IMM, RX_IMM_SIZE, true },
	{ "tx", ZONE_TX, TX_SIZE, true },
	/* Up to the next part: the MTP can write to all of it. */
	{ "rx-opportunistic", ZONE_RX_OPP, ZONE_RTKIT - ZONE_RX_OPP, true },
	{ "rtkit", ZONE_RTKIT, ZONE_SIZE - ZONE_RTKIT, true },
};

struct dchid_hdr {
	u8 hdr_len;
	u8 channel;
	__le16 length;
	u8 seq;
	u8 iface;
	__le16 pad;
} __packed;

struct dchid_subhdr {
	u8 flags;
	u8 unk;
	__le16 length;
	__le32 retcode;
} __packed;

struct dchid_init_hdr {
	u8 type;
	u8 unk1;
	u8 unk2;
	u8 iface;
	char name[16];
	u8 more_packets;
	u8 unkpad;
} __packed;

struct apple_mtp_scm_priv {
	struct apple_kbd_priv kbd;
	struct udevice *dart;
	u32 sid;
	void *asc;
	struct mbox_chan chan;
	struct apple_rtkit *rtk;
	phys_addr_t sram;
	fdt_size_t sram_size;

	void *zone;
	u32 rtkit_used;
	/* Bytes of INIT and READY frames kept for the OS after a u32 count. */
	u32 startup_len;
	u8 *pkt;

	int kbd_iface;
	u8 tx_seq;
	bool enabled;
	bool enable_pending;
	bool ready;
	bool failed;
	bool published;
	ulong last_rx;
};

static u32 dchid_sum(const void *buf, size_t size)
{
	u32 sum = 0;

	for (; size >= 4; size -= 4, buf += 4)
		sum += get_unaligned_le32(buf);
	return sum;
}

static void ring_read(const void *ring, u32 capacity, u32 pos, void *dst, u32 len)
{
	u32 first = min(len, capacity - pos);

	memcpy(dst, ring + RING_HDR + pos, first);
	memcpy(dst + first, ring + RING_HDR, len - first);
}

static void ring_write(void *ring, u32 capacity, u32 pos, const void *src, u32 len)
{
	u32 first = min(len, capacity - pos);

	memcpy(ring + RING_HDR + pos, src, first);
	memcpy(ring + RING_HDR, src + first, len - first);
}

/* Queue a feature SET_REPORT for the comm interface. */
static int apple_mtp_scm_command(struct apple_mtp_scm_priv *priv, const u8 *msg, size_t size)
{
	struct {
		struct dchid_hdr hdr;
		struct dchid_subhdr sub;
		u8 data[8];
		__le32 checksum;
	} __packed pkt = {};
	const u32 capacity = TX_SIZE - RING_HDR;
	void *ring = priv->zone + ZONE_TX;
	u32 producer = readl(ring), consumer = readl(ring + 4);
	u32 space;

	if (size > sizeof(pkt.data))
		return -EMSGSIZE;
	if (producer >= capacity || consumer >= capacity)
		return -EPROTO;
	/* A full ring would look empty: four bytes stay free. */
	space = (consumer + capacity - producer - 4) % capacity;
	if (space < sizeof(pkt))
		return -ENOSPC;

	pkt.hdr.hdr_len = sizeof(pkt.hdr);
	pkt.hdr.channel = DCHID_CHANNEL_CMD;
	pkt.hdr.length = cpu_to_le16(sizeof(pkt.sub) + sizeof(pkt.data));
	pkt.hdr.seq = priv->tx_seq++;
	pkt.hdr.iface = DCHID_IFACE_COMM;
	pkt.sub.flags = DCHID_FLAGS_FEATURE_SET;
	pkt.sub.length = cpu_to_le16(size);
	memcpy(pkt.data, msg, size);
	pkt.checksum = cpu_to_le32(0xffffffff - dchid_sum(&pkt, sizeof(pkt) - 4));

	ring_write(ring, capacity, producer, &pkt, sizeof(pkt));
	/* writel() orders the frame before the new producer. */
	writel((producer + sizeof(pkt)) % capacity, ring);
	dsb();
	return apple_rtkit_send_app(priv->rtk, SCM_TX_DOORBELL);
}

/* The OS replays these frames to learn the interfaces, as if it had started. */
static void apple_mtp_scm_keep(struct apple_mtp_scm_priv *priv, const void *frame, u32 size)
{
	void *area = priv->zone + ZONE_STARTUP;

	if (size > ZONE_STARTUP_SIZE - RING_HDR - priv->startup_len) {
		printf("mtpkbd: no room for a startup frame, the OS will miss it\n");
		return;
	}
	memcpy(area + RING_HDR + priv->startup_len, frame, size);
	priv->startup_len += size;
	writel(priv->startup_len, area);
}

static int apple_mtp_scm_frame(struct input_config *input, struct apple_mtp_scm_priv *priv,
			       const struct dchid_hdr *hdr, u32 size)
{
	const struct dchid_subhdr *sub = (const void *)(hdr + 1);
	u32 length = le16_to_cpu(hdr->length);
	u32 offset = sizeof(*sub), plen;
	const struct dchid_init_hdr *init;
	u8 *p;

	if (dchid_sum(hdr, size) != 0xffffffff) {
		printf("mtpkbd: bad frame (iface %u, channel %#x)\n", hdr->iface, hdr->channel);
		return 0;
	}
	if (hdr->channel == DCHID_CHANNEL_REPORT_TS)
		offset += DCHID_TS_SIZE;
	else if (hdr->channel != DCHID_CHANNEL_REPORT)
		return 0;
	if (length < offset || (sub->flags & DCHID_FLAGS_GROUP))
		return 0;
	plen = le16_to_cpu(sub->length);
	if (!plen || plen > length - offset)
		return 0;
	p = (u8 *)sub + offset;

	if (hdr->iface != DCHID_IFACE_COMM)
		return hdr->iface == priv->kbd_iface ?
			apple_kbd_handle_report(input, &priv->kbd, p, plen) : 0;

	init = (const void *)p;
	if (p[0] == DCHID_EVENT_INIT && plen >= sizeof(*init)) {
		apple_mtp_scm_keep(priv, hdr, size);
		if (!strncmp(init->name, "keyboard", sizeof(init->name))) {
			priv->kbd_iface = init->iface;
			priv->enable_pending = !init->more_packets;
		}
	} else if (p[0] == DCHID_EVENT_READY && plen >= 2) {
		apple_mtp_scm_keep(priv, hdr, size);
		if (p[1] == priv->kbd_iface)
			priv->ready = true;
	}
	return 0;
}

/* Handle one frame. Returns 1 if there was one, 0 if not. */
static int apple_mtp_scm_receive(struct input_config *input, struct apple_mtp_scm_priv *priv,
				 u32 offset, u32 ring_size, int *keys)
{
	const u32 capacity = ring_size - RING_HDR;
	void *ring = priv->zone + offset;
	/* readl() orders the indices before the frame. */
	u32 producer = readl(ring), consumer = readl(ring + 4);
	struct dchid_hdr *hdr = (void *)priv->pkt;
	u32 available, size;

	if (producer >= capacity || consumer >= capacity || ((producer | consumer) & 3))
		return -EPROTO;
	available = (producer + capacity - consumer) % capacity;
	if (available < sizeof(*hdr))
		return 0;
	ring_read(ring, capacity, consumer, hdr, sizeof(*hdr));
	size = sizeof(*hdr) + le16_to_cpu(hdr->length) + 4;
	if (hdr->hdr_len != sizeof(*hdr) || (size & 3))
		return -EPROTO;
	if (available < size)
		return 0;
	ring_read(ring, capacity, consumer, hdr, size);
	/* As Linux does: a skipped write must not expose this old header. */
	writeb(0, ring + RING_HDR + consumer);
	writel((consumer + size) % capacity, ring + 4);

	priv->last_rx = get_timer(0);
	*keys |= apple_mtp_scm_frame(input, priv, hdr, size) > 0;
	return 1;
}

static void apple_mtp_scm_rx(void *cookie, u64 message)
{
	struct apple_mtp_scm_priv *priv = dev_get_priv((struct udevice *)cookie);

	/* The rest are doorbells, and the rings are looked at on every check. */
	if (message == SCM_ENABLE_ACK)
		priv->enabled = true;
}

static int apple_mtp_scm_check(struct input_config *input)
{
	struct apple_mtp_scm_priv *priv = dev_get_priv(input->dev);
	int i, ret, imm, opp = 0, keys = 0;

	if (priv->failed)
		return 0;

	/* Doorbells and logs queue up in a small mailbox: empty it first. */
	for (i = 0; i < 32; i++) {
		ret = apple_rtkit_poll(priv->rtk, 0);
		if (ret == -ETIMEDOUT)
			break;
		if (ret) {
			printf("mtpkbd: MTP stopped answering (%d)\n", ret);
			priv->failed = true;
			return 0;
		}
	}

	/* One key at a time: the input FIFO drops what does not fit. */
	for (i = 0; i < 32 && !keys; i++) {
		imm = apple_mtp_scm_receive(input, priv, ZONE_RX_IMM, RX_IMM_SIZE, &keys);
		if (imm >= 0)
			opp = apple_mtp_scm_receive(input, priv, ZONE_RX_OPP, RX_OPP_SIZE, &keys);
		if (imm < 0 || opp < 0) {
			printf("mtpkbd: receive ring is corrupt\n");
			priv->failed = true;
			return 0;
		}
		if (!imm && !opp)
			break;
	}

	if (priv->enable_pending && get_timer(priv->last_rx) >= MTP_ENUM_QUIET_MS) {
		const u8 msg[2] = { DCHID_CMD_ENABLE_IFACE, priv->kbd_iface };

		priv->enable_pending = false;
		ret = apple_mtp_scm_command(priv, msg, sizeof(msg));
		if (ret)
			printf("mtpkbd: cannot enable the keyboard (%d)\n", ret);
	}
	return keys;
}

static int apple_mtp_scm_shmem_setup(void *cookie, struct apple_rtkit_buffer *buf)
{
	struct apple_mtp_scm_priv *priv = dev_get_priv((struct udevice *)cookie);
	u32 size;

	if (buf->is_mapped) {
		/* Linux accepts only addresses inside the MTP's own SRAM. */
		if (buf->dva < priv->sram || buf->size > priv->sram_size ||
		    buf->dva - priv->sram > priv->sram_size - buf->size)
			return -EFAULT;
		return 0;
	}
	/* The OS was already told about every buffer. */
	if (priv->published)
		return -EBUSY;
	if (!buf->size || buf->size > ZONE_SIZE - ZONE_RTKIT - priv->rtkit_used)
		return -ENOMEM;
	size = ALIGN(buf->size, SZ_16K);
	buf->buffer = priv->zone + ZONE_RTKIT + priv->rtkit_used;
	buf->dva = (phys_addr_t)buf->buffer;
	priv->rtkit_used += size;
	return 0;
}

/* The buffers are part of the zone, which outlives the session. */
static void apple_mtp_scm_shmem_destroy(void *cookie, struct apple_rtkit_buffer *buf)
{
}

static int apple_mtp_scm_alloc_zone(struct udevice *dev)
{
	struct apple_mtp_scm_priv *priv = dev_get_priv(dev);
	phys_addr_t addr;
	u64 window[2];
	int ret;

	ret = ofnode_read_u64_array(dev_ofnode(dev), "apple,dma-range", window, 2);
	if (ret)
		return ret;
	if (!window[1] || window[0] > ~0ULL - window[1])
		return -EINVAL;

	/* Inside the window, a physical address is a device address too. */
	addr = window[0] + window[1] - 1;
	ret = lmb_alloc_mem(LMB_MEM_ALLOC_MAX, ZONE_SIZE, &addr, ZONE_SIZE, LMB_NOOVERWRITE);
	if (ret)
		return ret;
	if (addr < window[0]) {
		lmb_free(addr, ZONE_SIZE, LMB_NOOVERWRITE);
		return -ENOMEM;
	}

	priv->zone = (void *)addr;
	memset(priv->zone, 0, ZONE_SIZE);
	flush_dcache_range(addr, addr + ZONE_SIZE);
	/*
	 * Uncached from here on (this option is Normal Non-cacheable on arm64):
	 * the two offsets of a ring have different writers and share a cache
	 * line with data, so cache maintenance could undo the firmware's write.
	 */
	mmu_set_region_dcache_behaviour(addr, ZONE_SIZE, DCACHE_WRITETHROUGH);
	return 0;
}

static void apple_mtp_scm_free_zone(struct apple_mtp_scm_priv *priv)
{
	phys_addr_t addr = (phys_addr_t)priv->zone;

	mmu_set_region_dcache_behaviour(addr, ZONE_SIZE, DCACHE_WRITEBACK);
	lmb_free(addr, ZONE_SIZE, LMB_NOOVERWRITE);
	priv->zone = NULL;
}

/* Set for good at the first start: a failed one must not be tried again. */
static bool apple_mtp_scm_booted;

/* Only for a session no OS will take: the firmware does not start again. */
static void apple_mtp_scm_stop(struct udevice *dev)
{
	struct apple_mtp_scm_priv *priv = dev_get_priv(dev);

	if (!priv->failed)
		apple_rtkit_shutdown(priv->rtk, APPLE_RTKIT_PWR_STATE_QUIESCED);
	writel(0, priv->asc + ASC_CPU_CTRL);
	readl(priv->asc + ASC_CPU_CTRL);
	apple_rtkit_free(priv->rtk);
	priv->rtk = NULL;
	priv->failed = true;
	/* The OS can then use the DART entry. */
	apple_dart_retained_unmap(priv->dart, priv->sid, (phys_addr_t)priv->zone + ZONE_DMA,
				  priv->zone + ZONE_TABLES);
}

static int apple_mtp_scm_boot(struct apple_mtp_scm_priv *priv)
{
	const phys_addr_t zone = (phys_addr_t)priv->zone;
	const u64 setup[] = {
		(zone + ZONE_RX_IMM) | SCM_INIT_RX_IMM,
		(zone + ZONE_RX_OPP) | SCM_INIT_RX_OPP,
		(zone + ZONE_TX) | SCM_INIT_TX,
		SCM_ENABLE,
	};
	ulong start;
	int i, ret;

	apple_mtp_scm_booted = true;
	writel(ASC_CPU_CTRL_RUN, priv->asc + ASC_CPU_CTRL);
	ret = apple_rtkit_boot(priv->rtk);
	if (!ret)
		ret = apple_rtkit_start_app(priv->rtk);
	for (i = 0; !ret && i < ARRAY_SIZE(setup); i++)
		ret = apple_rtkit_send_app(priv->rtk, setup[i]);
	if (ret)
		return ret;

	start = get_timer(0);
	while (!priv->enabled) {
		if (get_timer(start) >= SCM_ENABLE_TIMEOUT_MS)
			return -ETIMEDOUT;
		ret = apple_rtkit_poll(priv->rtk, 1000);
		if (ret && ret != -ETIMEDOUT)
			return ret;
	}
	/* The firmware finishes queuing its announcements, as in Linux. */
	start = get_timer(0);
	while (get_timer(start) < SCM_SETTLE_MS) {
		ret = apple_rtkit_poll(priv->rtk, 1000);
		if (ret && ret != -ETIMEDOUT)
			return ret;
	}
	return apple_rtkit_send_app(priv->rtk, SCM_START);
}

static int apple_mtp_scm_probe(struct udevice *dev)
{
	struct apple_mtp_scm_priv *priv = dev_get_priv(dev);
	struct keyboard_priv *uc_priv = dev_get_uclass_priv(dev);
	struct input_config *input = &uc_priv->input;
	struct ofnode_phandle_args args;
	int ret;

	priv->kbd_iface = -1;
	priv->asc = (void *)dev_read_addr_name(dev, "asc");
	priv->sram = dev_read_addr_size_name(dev, "sram", &priv->sram_size);
	if (priv->asc == (void *)FDT_ADDR_T_NONE || priv->sram == FDT_ADDR_T_NONE)
		return -EINVAL;
	ret = dev_read_phandle_with_args(dev, "iommus", "#iommu-cells", 0, 0, &args);
	if (ret)
		return ret;
	if (args.args_count != 1)
		return -EINVAL;
	priv->sid = args.args[0];
	ret = uclass_get_device_by_ofnode(UCLASS_IOMMU, args.node, &priv->dart);
	if (!ret)
		ret = mbox_get_by_index(dev, 0, &priv->chan);
	if (ret)
		return ret;
	/* Someone else's session, or one that failed: not ours to restart. */
	if (apple_mtp_scm_booted || readl(priv->asc + ASC_CPU_CTRL) & ASC_CPU_CTRL_RUN)
		return -EBUSY;

	priv->pkt = malloc(DCHID_MAX_PKT);
	if (!priv->pkt)
		return -ENOMEM;
	ret = apple_mtp_scm_alloc_zone(dev);
	if (ret)
		goto err_pkt;
	ret = apple_dart_retained_map(priv->dart, priv->sid, (phys_addr_t)priv->zone + ZONE_DMA,
				      ZONE_SIZE - ZONE_DMA, priv->zone + ZONE_TABLES);
	if (ret) {
		printf("mtpkbd: cannot map the MTP's memory (%d)\n", ret);
		goto err_zone;
	}
	priv->rtk = apple_rtkit_init(&priv->chan, dev, apple_mtp_scm_shmem_setup,
				     apple_mtp_scm_shmem_destroy);
	if (!priv->rtk) {
		ret = -ENOMEM;
		apple_dart_retained_unmap(priv->dart, priv->sid,
					  (phys_addr_t)priv->zone + ZONE_DMA,
					  priv->zone + ZONE_TABLES);
		goto err_zone;
	}
	apple_rtkit_set_app(priv->rtk, SCM_EP, apple_mtp_scm_rx);

	ret = apple_mtp_scm_boot(priv);
	if (ret) {
		printf("mtpkbd: the MTP did not start (%d)\n", ret);
		priv->failed = true;
		apple_mtp_scm_stop(dev);
		/* It ran with this memory: do not hand the zone out again. */
		goto err_pkt;
	}

	input->dev = dev;
	input->read_keys = apple_mtp_scm_check;
	input_add_tables(input, false);
	strcpy(uc_priv->sdev.name, "mtpkbd");
	ret = input_stdio_register(&uc_priv->sdev);
	if (!ret)
		return 0;
	apple_mtp_scm_stop(dev);
	goto err_pkt;

err_zone:
	apple_mtp_scm_free_zone(priv);
err_pkt:
	free(priv->pkt);
	return ret;
}

static int apple_mtp_scm_remove(struct udevice *dev)
{
	struct apple_mtp_scm_priv *priv = dev_get_priv(dev);

	/*
	 * The OS device tree describes the session: leave it running, and what
	 * the firmware sends from now on in the rings. Otherwise stop it, so
	 * that it does not write to memory the OS does not know about.
	 */
	if (priv->published) {
		apple_rtkit_free(priv->rtk);
		priv->rtk = NULL;
	} else if (priv->rtk) {
		apple_mtp_scm_stop(dev);
	}
	free(priv->pkt);
	return 0;
}

/* Reserve one part of the zone and return its phandle, or an error. */
static int apple_mtp_scm_fdt_reserve(void *blob, int part, u64 zone, u32 client)
{
	fdt64_t reg[2] = {
		cpu_to_fdt64(zone + zone_parts[part].offset),
		cpu_to_fdt64(zone_parts[part].size),
	};
	int resv = fdt_path_offset(blob, "/reserved-memory");
	char name[48];
	int node, ret;
	u32 phandle;

	if (resv < 0)
		return resv;
	if (fdt_address_cells(blob, resv) != 2 || fdt_size_cells(blob, resv) != 2)
		return -EINVAL;
	snprintf(name, sizeof(name), "mtp-%s@%llx", zone_parts[part].name,
		 zone + zone_parts[part].offset);
	node = fdt_subnode_offset(blob, resv, name);
	if (node == -FDT_ERR_NOTFOUND)
		node = fdt_add_subnode(blob, resv, name);
	if (node < 0)
		return node;
	ret = fdt_setprop(blob, node, "reg", reg, sizeof(reg));
	ret = ret ?: fdt_setprop_empty(blob, node, "no-map");
	if (!ret && zone_parts[part].dma) {
		ret = fdt_setprop_u32(blob, node, "iommu-addresses", client);
		ret = ret ?: fdt_appendprop(blob, node, "iommu-addresses", reg, sizeof(reg));
	}
	if (ret)
		return ret;
	phandle = fdt_get_phandle(blob, node);
	if (!phandle) {
		ret = fdt_generate_phandle(blob, &phandle);
		ret = ret ?: fdt_setprop_u32(blob, node, "phandle", phandle);
	}
	return ret ?: phandle;
}

static int apple_mtp_scm_publish(struct udevice *dev, void *blob)
{
	struct apple_mtp_scm_priv *priv = dev_get_priv(dev);
	struct apple_rtkit_buffer buffers[4];
	fdt32_t regions[ARRAY_SIZE(zone_parts)], inventory[4 * 5];
	char path[128], names[96];
	int i, n, node, ret, len = 0;
	u32 client;

	ret = ofnode_get_path(dev_ofnode(dev), path, sizeof(path));
	if (ret)
		return ret;
	node = fdt_path_offset(blob, path);
	if (node < 0)
		return node;
	/* Last to be set, so that it never describes half a handoff. */
	fdt_delprop(blob, node, "apple,rtkit-handoff");
	if (!priv->rtk || priv->failed || !priv->ready)
		return -ENODEV;

	client = fdt_get_phandle(blob, node);
	if (!client) {
		ret = fdt_generate_phandle(blob, &client);
		ret = ret ?: fdt_setprop_u32(blob, node, "phandle", client);
		if (ret)
			return ret;
	}
	for (i = 0; i < ARRAY_SIZE(zone_parts); i++) {
		ret = apple_mtp_scm_fdt_reserve(blob, i, (phys_addr_t)priv->zone, client);
		if (ret < 0)
			return ret;
		regions[i] = cpu_to_fdt32(ret);
		strcpy(names + len, zone_parts[i].name);
		len += strlen(zone_parts[i].name) + 1;
	}

	n = apple_rtkit_get_buffers(priv->rtk, buffers, ARRAY_SIZE(buffers));
	if (n < 0)
		return n;
	for (i = 0; i < n; i++) {
		inventory[5 * i] = cpu_to_fdt32(buffers[i].endpoint);
		inventory[5 * i + 1] = cpu_to_fdt32(buffers[i].dva >> 32);
		inventory[5 * i + 2] = cpu_to_fdt32(buffers[i].dva);
		inventory[5 * i + 3] = cpu_to_fdt32(buffers[i].size);
		inventory[5 * i + 4] = cpu_to_fdt32(buffers[i].is_mapped);
	}

	/* Adding nodes moved this one. */
	node = fdt_path_offset(blob, path);
	if (node < 0)
		return node;
	ret = fdt_setprop(blob, node, "memory-region", regions, sizeof(regions));
	ret = ret ?: fdt_setprop(blob, node, "memory-region-names", names, len);
	ret = ret ?: fdt_setprop(blob, node, "apple,rtkit-buffers", inventory,
				 n * 5 * sizeof(*inventory));
	return ret ?: fdt_setprop_string(blob, node, "apple,rtkit-handoff", SCM_HANDOFF);
}

static const struct udevice_id apple_mtp_scm_of_match[] = {
	{ .compatible = "apple,t8152-mtp-hid" },
	{ /* sentinel */ }
};

static const struct keyboard_ops apple_mtp_scm_ops = {
};

U_BOOT_DRIVER(apple_mtp_scm) = {
	.name = "apple_mtp_scm",
	.id = UCLASS_KEYBOARD,
	.of_match = apple_mtp_scm_of_match,
	.probe = apple_mtp_scm_probe,
	.remove = apple_mtp_scm_remove,
	.priv_auto = sizeof(struct apple_mtp_scm_priv),
	.ops = &apple_mtp_scm_ops,
	/* The MTP keeps running for the OS. */
	.flags = DM_FLAG_OS_PREPARE | DM_FLAG_LEAVE_PD_ON,
};

ofnode apple_mtp_scm_node(void)
{
	ofnode node;

	ofnode_for_each_compatible_node(node, "apple,t8152-mtp-hid")
		if (ofnode_is_enabled(node) &&
		    ofnode_valid(ofnode_find_subnode(node, "keyboard")))
			return node;
	return ofnode_null();
}

int apple_mtp_scm_start(void)
{
	struct keyboard_priv *uc_priv;
	struct apple_mtp_scm_priv *priv;
	struct udevice *dev;
	ulong start;
	int ret;

	ret = uclass_get_device_by_ofnode(UCLASS_KEYBOARD, apple_mtp_scm_node(), &dev);
	if (ret)
		return ret;
	priv = dev_get_priv(dev);
	uc_priv = dev_get_uclass_priv(dev);
	/* The boot scan may not look at the keyboard for a while. */
	start = get_timer(0);
	while (!priv->ready && !priv->failed && get_timer(start) < MTP_STARTUP_WAIT_MS)
		apple_mtp_scm_check(&uc_priv->input);
	return priv->ready && !priv->failed ? 0 : -ETIMEDOUT;
}

int apple_mtp_scm_fdt_fixup(void *blob)
{
	struct apple_mtp_scm_priv *priv;
	struct udevice *dev;
	int ret;

	ret = uclass_find_device_by_ofnode(UCLASS_KEYBOARD, apple_mtp_scm_node(), &dev);
	if (ret || dev->driver != DM_DRIVER_GET(apple_mtp_scm) || !device_active(dev))
		return 0;
	priv = dev_get_priv(dev);
	ret = apple_mtp_scm_publish(dev, blob);
	if (!ret) {
		priv->published = true;
		return 0;
	}
	printf("mtpkbd: cannot hand the keyboard to the OS (%d)\n", ret);
	/*
	 * An earlier table promises a running session, and the firmware keeps
	 * writing to its memory: an OS must not start with this one instead.
	 * Without such a table the session is stopped before the OS starts.
	 */
	return priv->published ? ret : 0;
}
