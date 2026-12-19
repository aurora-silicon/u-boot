// SPDX-License-Identifier: GPL-2.0+
/*
 * Apple Silicon Aura GL2 fTPM pre-OS driver for U-Boot (UCLASS_TPM v2).
 *
 * Bridges U-Boot's TPM 2.0 stack and EFI_TCG2_PROTOCOL directly to Aura's
 * resident GL2 fTPM carveout ("aurora,gl2-ftpm-v1") during pre-OS boot
 * (before the OS activates SPRR/GXF) so U-Boot, Limine, UKI, command line,
 * and initrd measurements extend the exact same PCRs and TCG 2.0 event log
 * seeded by Aura Stage 2.
 */

#include <dm.h>
#include <log.h>
#include <tpm-v2.h>
#include <tpm_tcg2.h>
#include <asm/io.h>
#include <linux/unaligned/be_byteshift.h>

#define GL2_FTPM_RO_OFF		0x20000UL
#define GL2_FTPM_MBOX_OFF	0x30000UL
#define GL2_FTPM_CORE_SIZE	0xb4000UL /* 720 KiB core (PPL metadata is in reg[1]) */
#define GL2_FTPM_PREOS_OFF	0x0600UL

#define GL2_FTPM_RO_MAGIC	0x474c3252U /* "GL2R" */
#define GL2_FTPM_PING_MAGIC	0x474c3254U /* "GL2T" */
#define GL2_FTPM_MIN_ABI_VER	3U
#define GL2_FTPM_MAX_TPM_BUF	4096U
#define GL2_FTPM_TCG_LOG_CAP	16384U

#define GL2_FTPM_OP_PING	0ULL
#define GL2_FTPM_OP_SUBMIT_TPM2	1ULL

/* Offset of magic, version, tcg_log_len and tcg_log[] inside struct gl2_ftpm_ro_view */
#define GL2_RO_OFF_MAGIC	0x0000UL
#define GL2_RO_OFF_VERSION	0x0004UL
#define GL2_RO_OFF_TCG_LOG_LEN	0x001cUL
#define GL2_RO_OFF_TCG_LOG	0x23b8UL

struct gl2_ftpm_mbox {
	u32 req_seq;
	s32 last_rc;
	u32 cmd_len;
	u32 resp_len;
	u8 cmd_buf[GL2_FTPM_MAX_TPM_BUF];
	u8 resp_buf[GL2_FTPM_MAX_TPM_BUF];
};

typedef s64 (*gl2_preos_fn)(u64 op, u64 arg0, u64 arg1, u64 arg2);

static inline s64 apple_gl2_preos_call(gl2_preos_fn fn, u64 op, u64 arg0,
				       u64 arg1, u64 arg2)
{
	register u64 r0 asm("x0") = op;
	register u64 r1 asm("x1") = arg0;
	register u64 r2 asm("x2") = arg1;
	register u64 r3 asm("x3") = arg2;
	register gl2_preos_fn target asm("x9") = fn;

	asm volatile(
		"str x18, [sp, #-16]!\n"
		"blr %[fn]\n"
		"ldr x18, [sp], #16\n"
		: "+r"(r0), "+r"(r1), "+r"(r2), "+r"(r3), [fn] "+r"(target)
		:
		: "x4", "x5", "x6", "x7", "x8", "x10", "x11", "x12", "x13",
		  "x14", "x15", "x16", "x17", "x30", "memory", "cc");
	return (s64)r0;
}

struct apple_gl2_tpm_priv {
	uintptr_t base;
	size_t size;
	struct gl2_ftpm_mbox *mbox;
	gl2_preos_fn call_fn;
	bool is_open;
};

static int apple_gl2_tpm_open(struct udevice *dev)
{
	struct apple_gl2_tpm_priv *priv = dev_get_priv(dev);

	if (priv->is_open)
		return -EBUSY;
	priv->is_open = true;
	return 0;
}

static int apple_gl2_tpm_close(struct udevice *dev)
{
	struct apple_gl2_tpm_priv *priv = dev_get_priv(dev);

	priv->is_open = false;
	return 0;
}

static int apple_gl2_tpm_get_desc(struct udevice *dev, char *buf, int size)
{
	if (size < 32)
		return -ENOSPC;
	return snprintf(buf, size, "Apple Silicon Aura GL2 fTPM 2.0");
}

static int apple_gl2_tpm_xfer(struct udevice *dev, const u8 *sendbuf,
			      size_t send_size, u8 *recvbuf, size_t *recv_len)
{
	struct apple_gl2_tpm_priv *priv = dev_get_priv(dev);
	struct gl2_ftpm_mbox *mbox = priv->mbox;
	size_t resp_len;
	s64 rc;

	if (!sendbuf || !recvbuf || !recv_len)
		return -EINVAL;
	if (send_size < 10 || send_size > GL2_FTPM_MAX_TPM_BUF)
		return -EINVAL;

	memcpy(mbox->cmd_buf, sendbuf, send_size);
	mbox->cmd_len = (u32)send_size;
	dsb();

	rc = apple_gl2_preos_call(priv->call_fn, GL2_FTPM_OP_SUBMIT_TPM2,
				  (u64)send_size, 0, 0);
	dsb();
	if (rc < 10 || rc > GL2_FTPM_MAX_TPM_BUF)
		return rc < 0 ? (int)rc : -EIO;

	resp_len = get_unaligned_be32(mbox->resp_buf + 2);
	if (resp_len < 10 || resp_len > (size_t)rc || resp_len > *recv_len)
		return -EIO;

	memcpy(recvbuf, mbox->resp_buf, resp_len);
	*recv_len = resp_len;
	return 0;
}

int tcg2_platform_get_log(struct udevice *dev, void **addr, u32 *size)
{
	struct apple_gl2_tpm_priv *priv;
	u32 log_len;

	if (!dev || !device_is_compatible(dev, "aurora,gl2-ftpm-v1"))
		return -ENODEV;

	priv = dev_get_priv(dev);
	if (!priv || !priv->base)
		return -ENODEV;

	log_len = readl((void *)(priv->base + GL2_FTPM_RO_OFF + GL2_RO_OFF_TCG_LOG_LEN));
	if (!log_len || log_len > GL2_FTPM_TCG_LOG_CAP)
		return -ENOENT;

	*addr = (void *)(priv->base + GL2_FTPM_RO_OFF + GL2_RO_OFF_TCG_LOG);
	*size = GL2_FTPM_TCG_LOG_CAP;
	return 0;
}

static int apple_gl2_tpm_probe(struct udevice *dev)
{
	struct tpm_chip_priv *chip = dev_get_uclass_priv(dev);
	struct apple_gl2_tpm_priv *priv = dev_get_priv(dev);
	fdt_addr_t base;
	fdt_size_t size = 0;
	u32 magic, version;
	s64 ping;

	base = dev_read_addr_size(dev, &size);
	if (base == FDT_ADDR_T_NONE || size < GL2_FTPM_CORE_SIZE)
		return -ENODEV;

	magic = readl((void *)((uintptr_t)base + GL2_FTPM_RO_OFF + GL2_RO_OFF_MAGIC));
	version = readl((void *)((uintptr_t)base + GL2_FTPM_RO_OFF + GL2_RO_OFF_VERSION));
	if (magic != GL2_FTPM_RO_MAGIC || version < GL2_FTPM_MIN_ABI_VER)
		return -ENODEV;

	priv->base = (uintptr_t)base;
	priv->size = (size_t)size;
	priv->mbox = (struct gl2_ftpm_mbox *)(priv->base + GL2_FTPM_MBOX_OFF);
	priv->call_fn = (gl2_preos_fn)(priv->base + GL2_FTPM_PREOS_OFF);

	ping = apple_gl2_preos_call(priv->call_fn, GL2_FTPM_OP_PING, 0, 0, 0);
	if (ping != GL2_FTPM_PING_MAGIC) {
		log_err("apple_gl2_tpm: pre-OS ping failed (%lld)\n", ping);
		return -EIO;
	}

	chip->version = TPM_V2;
	chip->pcr_count = 24;
	chip->pcr_select_min = 3;
	return 0;
}

static const struct tpm_ops apple_gl2_tpm_ops = {
	.open		= apple_gl2_tpm_open,
	.close		= apple_gl2_tpm_close,
	.get_desc	= apple_gl2_tpm_get_desc,
	.xfer		= apple_gl2_tpm_xfer,
};

static const struct udevice_id apple_gl2_tpm_ids[] = {
	{ .compatible = "aurora,gl2-ftpm-v1" },
	{ }
};

U_BOOT_DRIVER(tpm2_apple_gl2) = {
	.name		= "tpm2_apple_gl2",
	.id		= UCLASS_TPM,
	.of_match	= apple_gl2_tpm_ids,
	.ops		= &apple_gl2_tpm_ops,
	.probe		= apple_gl2_tpm_probe,
	.priv_auto	= sizeof(struct apple_gl2_tpm_priv),
};
