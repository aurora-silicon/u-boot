// SPDX-License-Identifier: GPL-2.0+
/*
 * Copyright (C) 2021 Mark Kettenis <kettenis@openbsd.org>
 */

#include <cpu_func.h>
#include <dm.h>
#include <dm/device_compat.h>
#include <iommu.h>
#include <linux/bitfield.h>
#include <linux/iopoll.h>
#include <linux/sizes.h>
#include <lmb.h>
#include <mapmem.h>
#include <memalign.h>
#include <asm/global_data.h>
#include <asm/io.h>
#include <asm/system.h>
#include <asm/arch/dart.h>

DECLARE_GLOBAL_DATA_PTR;

#define DART_PARAMS2		0x0004
#define  DART_PARAMS2_BYPASS_SUPPORT	BIT(0)
#define  DART_T8110_PARAMS2_CTC		BIT(4)

#define DART_T8020_TLB_CMD		0x0020
#define  DART_T8020_TLB_CMD_FLUSH		BIT(20)
#define  DART_T8020_TLB_CMD_BUSY		BIT(2)
#define DART_T8020_TLB_SIDMASK		0x0034
#define DART_T8020_ERROR		0x0040
#define DART_T8020_ERROR_ADDR_LO	0x0050
#define DART_T8020_ERROR_ADDR_HI	0x0054
#define DART_T8020_CONFIG		0x0060
#define  DART_T8020_CONFIG_LOCK			BIT(15)
#define DART_T8020_SID_ENABLE		0x00fc
#define DART_T8020_TCR_BASE		0x0100
#define  DART_T8020_TCR_TRANSLATE_ENABLE	BIT(7)
#define  DART_T8020_TCR_BYPASS_DART		BIT(8)
#define  DART_T8020_TCR_BYPASS_DAPF		BIT(12)
#define DART_T8020_TTBR_BASE		0x0200
#define  DART_T8020_TTBR_VALID			BIT(31)

#define DART_T8110_PARAMS3		0x0008
#define  DART_T8110_PARAMS3_PA_WIDTH	GENMASK(29, 24)
#define  DART_T8110_PARAMS3_VA_WIDTH	GENMASK(21, 16)
#define DART_T8110_PARAMS4		0x000c
#define  DART_T8110_PARAMS4_NSID_MASK		(0x1ff << 0)
#define  DART_T8110_MAX_STREAMS			256
#define DART_T8110_TLB_CMD		0x0080
#define  DART_T8110_TLB_CMD_BUSY		BIT(31)
#define  DART_T8110_TLB_CMD_V2			BIT(15)
#define  DART_T8110_TLB_CMD_OP		GENMASK(10, 8)
#define  DART_T8110_TLB_CMD_OP_FLUSH_SID	1
#define  DART_T8110_TLB_CMD_STREAM		GENMASK(7, 0)
#define DART_T8110_CTC_FLUSH		0x0600
#define DART_T8110_ERROR		0x0100
#define DART_T8110_ERROR_MASK		0x0104
#define DART_T8110_ERROR_ADDR_LO	0x0170
#define DART_T8110_ERROR_ADDR_HI	0x0174
#define DART_T8110_PROTECT		0x0200
#define  DART_T8110_PROTECT_TTBR_TCR		BIT(0)
#define DART_T8110_SID_ENABLE_BASE	0x0c00
#define DART_T8110_TCR_BASE		0x1000
#define  DART_T8110_TCR_FOUR_LEVEL		BIT(3)
#define  DART_T8110_TCR_BYPASS_DAPF		BIT(2)
#define  DART_T8110_TCR_BYPASS_DART		BIT(1)
#define  DART_T8110_TCR_TRANSLATE_ENABLE	BIT(0)
#define DART_T8110_TTBR_BASE		0x1400
#define  DART_T8110_TTBR_VALID			BIT(0)
#define  DART_T8110_TTBR_ADDR_SHIFT		2
#define  DART_T8110_TTBR_SHIFT			14
#define DART_T8110_PTE_PADDR_MASK	GENMASK_ULL(37, 10)
#define DART_T8110_PTE_PADDR_SHIFT	4
#define DART_T8110_PTE_VALID		BIT(0)
#define DART_T8110_PTE_NO_CACHE		BIT(1)
#define DART_MAX_PT_PAGES		16

#define DART_SID_ENABLE(priv, idx) \
	((priv)->sid_enable_base + 4 * (idx))
#define DART_TCR(priv, sid)	((priv)->tcr_base + 4 * (sid))
#define DART_TTBR(priv, sid, idx)	\
	((priv)->ttbr_base + 4 * (priv)->nttbr * (sid) + 4 * (idx))
#define  DART_TTBR_SHIFT	12

#define DART_ALL_STREAMS(priv)	((1U << (priv)->nsid) - 1)

/* Match Linux's apple-dart.c TLB flush timeout. */
#define DART_TLB_FLUSH_TIMEOUT_US	100

#define DART_PAGE_SIZE		SZ_16K
#define DART_PAGE_MASK		(DART_PAGE_SIZE - 1)

#define DART_L1_TABLE		0x3
#define DART_L2_INVAL		0
#define DART_L2_VALID		BIT(0)
#define DART_L2_FULL_PAGE	BIT(1)
#define DART_L2_START(addr)	((((addr) & DART_PAGE_MASK) >> 2) << 52)
#define DART_L2_END(addr)	((((addr) & DART_PAGE_MASK) >> 2) << 40)

struct apple_dart_priv {
	struct udevice *dev;
	void *base;
	u64 *l0, *l1, *l2;
	phys_addr_t l0_pa;
	phys_addr_t pt_pages[DART_MAX_PT_PAGES];
	int npt_pages;
	int bypass, shift;
	u32 ias, oas;
	u16 version;
	bool four_level;
	bool ctc_flush;
	/* Leave bypass or 4-level tables in place at removal: a coprocessor still uses them. */
	bool retain_bypass;
	/*
	 * apple,retain-translation: iBoot left live tables here that running
	 * firmware depends on. Such a DART is never reset, neither at probe nor
	 * at removal, and only apple_dart_retained_map() changes its tables.
	 */
	bool retained;

	struct lmb io_lmb;

	dma_addr_t dvabase;
	dma_addr_t dvaend;

	int nsid;
	int nttbr;
	int sid_enable_base;
	int tcr_base;
	u32 tcr_translate_enable;
	u32 tcr_bypass;
	u32 tcr_bypass_dart;
	int ttbr_base;
	u32 ttbr_valid;
	int (*flush_tlb)(struct apple_dart_priv *priv);
};

static u64 *apple_dart_alloc_pt_page(struct apple_dart_priv *priv,
				     phys_addr_t *paddr_out)
{
	phys_addr_t addr;
	u64 *tbl;

	if (priv->npt_pages >= DART_MAX_PT_PAGES)
		return NULL;

	addr = (1ULL << priv->oas) - 1;
	if (lmb_alloc_mem(LMB_MEM_ALLOC_MAX, DART_PAGE_SIZE, &addr,
			  DART_PAGE_SIZE, LMB_NOOVERWRITE))
		return NULL;

	tbl = map_sysmem(addr, DART_PAGE_SIZE);
	memset(tbl, 0, DART_PAGE_SIZE);
	flush_dcache_range((unsigned long)tbl,
			   (unsigned long)tbl + DART_PAGE_SIZE);
	priv->pt_pages[priv->npt_pages++] = addr;
	*paddr_out = addr;
	return tbl;
}

static void apple_dart_free_pt_pages(struct apple_dart_priv *priv)
{
	int i;

	for (i = 0; i < priv->npt_pages; i++)
		lmb_free(priv->pt_pages[i], DART_PAGE_SIZE, LMB_NOOVERWRITE);
	priv->npt_pages = 0;
	priv->l0 = NULL;
	priv->l0_pa = 0;
}

static int apple_dart_t8020_flush_tlb(struct apple_dart_priv *priv)
{
	u32 val;
	int ret;

	dsb();

	writel(DART_ALL_STREAMS(priv), priv->base + DART_T8020_TLB_SIDMASK);
	writel(DART_T8020_TLB_CMD_FLUSH, priv->base + DART_T8020_TLB_CMD);
	ret = readl_poll_timeout(priv->base + DART_T8020_TLB_CMD, val,
				 !(val & DART_T8020_TLB_CMD_BUSY),
				 DART_TLB_FLUSH_TIMEOUT_US);
	if (ret)
		dev_err(priv->dev, "TLB flush timed out (cmd=%#x)\n", val);

	return ret;
}

static int apple_dart_t8110_flush_tlb(struct apple_dart_priv *priv)
{
	int sid, ret;
	u32 val;

	dsb();

	/* OP=1 flushes one SID, not all streams. Match Linux's sequence. */
	for (sid = 0; sid < priv->nsid; sid++) {
		u32 cmd = FIELD_PREP(DART_T8110_TLB_CMD_OP,
				     DART_T8110_TLB_CMD_OP_FLUSH_SID) |
			  FIELD_PREP(DART_T8110_TLB_CMD_STREAM, sid);

		if (priv->version >= 0x0202)
			cmd |= DART_T8110_TLB_CMD_V2;
		writel(cmd, priv->base + DART_T8110_TLB_CMD);
		ret = readl_poll_timeout(priv->base + DART_T8110_TLB_CMD, val,
					 !(val & DART_T8110_TLB_CMD_BUSY),
					 DART_TLB_FLUSH_TIMEOUT_US);
		if (ret) {
			dev_err(priv->dev,
				"TLB flush timed out for stream %d (cmd=%#x)\n",
				sid, val);
			return ret;
		}
	}
	if (priv->ctc_flush && priv->version >= 0x0202)
		writel(0, priv->base + DART_T8110_CTC_FLUSH);

	return 0;
}

static void apple_dart_4l_clear_range(struct apple_dart_priv *priv,
				      dma_addr_t dva, phys_size_t size)
{
	dma_addr_t end = dva + size;
	dma_addr_t cur;
	u64 *dirty_l2 = NULL;

	for (cur = dva; cur < end; cur += DART_PAGE_SIZE) {
		size_t idx0 = (cur >> 36) & 0x7ff;
		size_t idx1 = (cur >> 25) & 0x7ff;
		size_t idx2 = (cur >> 14) & 0x7ff;
		phys_addr_t l1_pa, l2_pa;
		u64 *l1, *l2;

		if (!(priv->l0[idx0] & DART_T8110_PTE_VALID))
			continue;
		l1_pa = (priv->l0[idx0] & DART_T8110_PTE_PADDR_MASK) <<
			DART_T8110_PTE_PADDR_SHIFT;
		l1 = map_sysmem(l1_pa, DART_PAGE_SIZE);
		if (!(l1[idx1] & DART_T8110_PTE_VALID))
			continue;
		l2_pa = (l1[idx1] & DART_T8110_PTE_PADDR_MASK) <<
			DART_T8110_PTE_PADDR_SHIFT;
		l2 = map_sysmem(l2_pa, DART_PAGE_SIZE);
		if (dirty_l2 && dirty_l2 != l2)
			flush_dcache_range((unsigned long)dirty_l2,
					   (unsigned long)dirty_l2 +
					   DART_PAGE_SIZE);
		l2[idx2] = DART_L2_INVAL;
		dirty_l2 = l2;
	}
	if (dirty_l2)
		flush_dcache_range((unsigned long)dirty_l2,
				   (unsigned long)dirty_l2 + DART_PAGE_SIZE);
}

static int apple_dart_4l_map_range(struct apple_dart_priv *priv,
				   dma_addr_t dva, phys_addr_t paddr,
				   phys_size_t size, bool *dva_tainted)
{
	phys_size_t off;
	u64 *dirty_l2 = NULL;
	int ret;

	if (dva_tainted)
		*dva_tainted = false;

	for (off = 0; off < size; off += DART_PAGE_SIZE) {
		dma_addr_t cur_dva = dva + off;
		phys_addr_t cur_pa = paddr + off;
		size_t idx0 = (cur_dva >> 36) & 0x7ff;
		size_t idx1 = (cur_dva >> 25) & 0x7ff;
		size_t idx2 = (cur_dva >> 14) & 0x7ff;
		phys_addr_t l1_pa, l2_pa;
		u64 *l1, *l2;

		if (priv->l0[idx0] & DART_T8110_PTE_VALID) {
			l1_pa = (priv->l0[idx0] & DART_T8110_PTE_PADDR_MASK) <<
				DART_T8110_PTE_PADDR_SHIFT;
			l1 = map_sysmem(l1_pa, DART_PAGE_SIZE);
		} else {
			l1 = apple_dart_alloc_pt_page(priv, &l1_pa);
			if (!l1) {
				ret = -ENOMEM;
				goto err_rollback;
			}
			priv->l0[idx0] = ((l1_pa >> DART_T8110_PTE_PADDR_SHIFT) &
					  DART_T8110_PTE_PADDR_MASK) |
					 DART_T8110_PTE_VALID;
			flush_dcache_range((unsigned long)priv->l0,
					   (unsigned long)priv->l0 +
					   DART_PAGE_SIZE);
		}

		if (l1[idx1] & DART_T8110_PTE_VALID) {
			l2_pa = (l1[idx1] & DART_T8110_PTE_PADDR_MASK) <<
				DART_T8110_PTE_PADDR_SHIFT;
			l2 = map_sysmem(l2_pa, DART_PAGE_SIZE);
		} else {
			l2 = apple_dart_alloc_pt_page(priv, &l2_pa);
			if (!l2) {
				ret = -ENOMEM;
				goto err_rollback;
			}
			l1[idx1] = ((l2_pa >> DART_T8110_PTE_PADDR_SHIFT) &
				    DART_T8110_PTE_PADDR_MASK) |
				   DART_T8110_PTE_VALID;
			flush_dcache_range((unsigned long)l1,
					   (unsigned long)l1 + DART_PAGE_SIZE);
		}

		if (dirty_l2 && dirty_l2 != l2)
			flush_dcache_range((unsigned long)dirty_l2,
					   (unsigned long)dirty_l2 +
					   DART_PAGE_SIZE);
		l2[idx2] = ((cur_pa >> DART_T8110_PTE_PADDR_SHIFT) &
			    DART_T8110_PTE_PADDR_MASK) |
			   DART_L2_VALID | DART_L2_START(0LL) |
			   DART_L2_END(~0LL);
		dirty_l2 = l2;
	}
	if (dirty_l2)
		flush_dcache_range((unsigned long)dirty_l2,
				   (unsigned long)dirty_l2 + DART_PAGE_SIZE);

	ret = priv->flush_tlb(priv);
	if (ret) {
		apple_dart_4l_clear_range(priv, dva, size);
		if (dva_tainted)
			*dva_tainted = true;
		return ret;
	}

	return 0;

err_rollback:
	if (off) {
		apple_dart_4l_clear_range(priv, dva, off);
		if (priv->flush_tlb(priv) && dva_tainted)
			*dva_tainted = true;
	}
	return ret;
}

static dma_addr_t apple_dart_map(struct udevice *dev, void *addr, size_t size)
{
	struct apple_dart_priv *priv = dev_get_priv(dev);
	phys_addr_t paddr, dva;
	phys_size_t psize, off;
	size_t i, idx, npages;
	int ret;

	if (priv->retained)
		return IOMMU_DMA_MAPPING_ERROR;
	if (priv->bypass)
		return (phys_addr_t)addr;

	if ((!priv->l2 && !(priv->four_level && priv->l0)) || !size)
		return IOMMU_DMA_MAPPING_ERROR;

	paddr = ALIGN_DOWN((phys_addr_t)addr, DART_PAGE_SIZE);
	off = (phys_addr_t)addr - paddr;
	if (off >= priv->dvaend - priv->dvabase ||
	    size > priv->dvaend - priv->dvabase - off)
		return IOMMU_DMA_MAPPING_ERROR;
	psize = ALIGN(size + off, DART_PAGE_SIZE);

	if (priv->four_level) {
		u64 pa_limit = 1ULL << priv->oas;

		if (paddr >= pa_limit || psize > pa_limit - paddr)
			return IOMMU_DMA_MAPPING_ERROR;
	}

	dva = io_lmb_alloc(&priv->io_lmb, psize, DART_PAGE_SIZE);
	if (!dva) {
		dev_err(dev, "DVA allocation failed for %#llx bytes\n",
			(unsigned long long)psize);
		return IOMMU_DMA_MAPPING_ERROR;
	}
	if ((dva & DART_PAGE_MASK) || dva < priv->dvabase ||
	    dva >= priv->dvaend || psize > priv->dvaend - dva) {
		dev_err(dev, "DVA allocation %#llx+%#llx out of bounds\n",
			(unsigned long long)dva, (unsigned long long)psize);
		return IOMMU_DMA_MAPPING_ERROR;
	}

	if (priv->four_level) {
		bool dva_tainted = false;

		ret = apple_dart_4l_map_range(priv, dva, paddr, psize,
					      &dva_tainted);
		if (ret) {
			if (!dva_tainted)
				io_lmb_free(&priv->io_lmb, dva, psize);
			return IOMMU_DMA_MAPPING_ERROR;
		}
		return dva + off;
	}

	idx = dva / DART_PAGE_SIZE;
	npages = psize / DART_PAGE_SIZE;
	for (i = 0; i < npages; i++) {
		priv->l2[idx + i] = (paddr  >> priv->shift) | DART_L2_VALID |
			DART_L2_START(0LL) | DART_L2_END(~0LL);
		paddr += DART_PAGE_SIZE;
	}
	flush_dcache_range((unsigned long)&priv->l2[idx],
			   (unsigned long)&priv->l2[idx + npages]);
	ret = priv->flush_tlb(priv);
	if (ret) {
		for (i = 0; i < npages; i++)
			priv->l2[idx + i] = DART_L2_INVAL;
		flush_dcache_range((unsigned long)&priv->l2[idx],
				   (unsigned long)&priv->l2[idx + npages]);
		/* Keep DVA reserved so a stale TLB entry cannot be reused. */
		return IOMMU_DMA_MAPPING_ERROR;
	}

	return dva + off;
}

static void apple_dart_unmap(struct udevice *dev, dma_addr_t addr, size_t size)
{
	struct apple_dart_priv *priv = dev_get_priv(dev);
	phys_addr_t dva;
	phys_size_t psize, off;
	size_t i, idx, npages;

	if (priv->retained || priv->bypass || iommu_dma_mapping_error(addr) ||
	    (!priv->l2 && !(priv->four_level && priv->l0)) || !size)
		return;

	if (addr < priv->dvabase || addr >= priv->dvaend ||
	    size > priv->dvaend - addr) {
		dev_err(dev, "Refusing out-of-range DVA unmap %#llx+%#zx\n",
			(unsigned long long)addr, size);
		return;
	}

	dva = ALIGN_DOWN(addr, DART_PAGE_SIZE);
	off = addr - dva;
	psize = ALIGN(size + off, DART_PAGE_SIZE);

	if (priv->four_level) {
		apple_dart_4l_clear_range(priv, dva, psize);
		if (priv->flush_tlb(priv))
			/* Keep DVA reserved if TLB invalidation failed. */
			return;
		io_lmb_free(&priv->io_lmb, dva, psize);
		return;
	}

	idx = dva / DART_PAGE_SIZE;
	npages = psize / DART_PAGE_SIZE;
	for (i = 0; i < npages; i++)
		priv->l2[idx + i] = DART_L2_INVAL;
	flush_dcache_range((unsigned long)&priv->l2[idx],
			   (unsigned long)&priv->l2[idx + npages]);
	if (priv->flush_tlb(priv))
		/* Keep DVA reserved if TLB invalidation failed. */
		return;

	io_lmb_free(&priv->io_lmb, dva, psize);
}

static struct iommu_ops apple_dart_ops = {
	.map = apple_dart_map,
	.unmap = apple_dart_unmap,
};

static int apple_dart_probe(struct udevice *dev)
{
	struct apple_dart_priv *priv = dev_get_priv(dev);
	dma_addr_t addr;
	phys_addr_t l2;
	int ntte, nl1, nl2;
	int ret, sid, i;
	u32 params2, params3, params4;

	priv->dev = dev;
	priv->base = dev_read_addr_ptr(dev);
	if (!priv->base)
		return -EINVAL;

	/* Before any write: other coprocessors translate through this DART. */
	if (dev_read_bool(dev, "apple,retain-translation")) {
		if (!device_is_compatible(dev, "apple,t8110-dart"))
			return -EOPNOTSUPP;
		params3 = readl(priv->base + DART_T8110_PARAMS3);
		priv->ias = FIELD_GET(DART_T8110_PARAMS3_VA_WIDTH, params3);
		priv->oas = FIELD_GET(DART_T8110_PARAMS3_PA_WIDTH, params3);
		priv->version = params3 & 0xffff;
		priv->nsid = readl(priv->base + DART_T8110_PARAMS4) &
			     DART_T8110_PARAMS4_NSID_MASK;
		priv->retained = true;
		/* The firmware keeps translating after U-Boot. */
		dev_or_flags(dev, DM_FLAG_LEAVE_PD_ON);
		return 0;
	}

	if (device_is_compatible(dev, "apple,t8110-dart")) {
		/*
		 * A DART the firmware locked (e.g. the display DARTs) keeps
		 * translation tables the firmware depends on and ignores or
		 * faults on writes to them.  Never reset one.
		 */
		if (readl(priv->base + DART_T8110_PROTECT) &
		    DART_T8110_PROTECT_TTBR_TCR) {
			dev_err(dev, "DART is locked by firmware\n");
			return -EPERM;
		}

		params3 = readl(priv->base + DART_T8110_PARAMS3);
		priv->ias = FIELD_GET(DART_T8110_PARAMS3_VA_WIDTH, params3);
		priv->oas = FIELD_GET(DART_T8110_PARAMS3_PA_WIDTH, params3);
		priv->version = params3 & 0xffff;
		priv->four_level = priv->ias > 36;
		priv->ctc_flush = !!(readl(priv->base + DART_PARAMS2) &
				     DART_T8110_PARAMS2_CTC);

		params4 = readl(priv->base + DART_T8110_PARAMS4);
		priv->nsid = params4 & DART_T8110_PARAMS4_NSID_MASK;
		if (!priv->nsid || priv->nsid > DART_T8110_MAX_STREAMS) {
			dev_err(dev, "Invalid DART stream count %d\n",
				priv->nsid);
			return -EINVAL;
		}
		priv->nttbr = 1;
		priv->sid_enable_base = DART_T8110_SID_ENABLE_BASE;
		priv->tcr_base = DART_T8110_TCR_BASE;
		priv->tcr_translate_enable = DART_T8110_TCR_TRANSLATE_ENABLE;
		priv->tcr_bypass =
		    DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
		priv->tcr_bypass_dart = DART_T8110_TCR_BYPASS_DART;
		priv->ttbr_base = DART_T8110_TTBR_BASE;
		priv->ttbr_valid = DART_T8110_TTBR_VALID;
		priv->flush_tlb = apple_dart_t8110_flush_tlb;
	} else {
		priv->nsid = 16;
		priv->nttbr = 4;
		priv->sid_enable_base = DART_T8020_SID_ENABLE;
		priv->tcr_base = DART_T8020_TCR_BASE;
		priv->tcr_translate_enable = DART_T8020_TCR_TRANSLATE_ENABLE;
		priv->tcr_bypass =
		    DART_T8020_TCR_BYPASS_DAPF | DART_T8020_TCR_BYPASS_DART;
		priv->tcr_bypass_dart = DART_T8020_TCR_BYPASS_DART;
		priv->ttbr_base = DART_T8020_TTBR_BASE;
		priv->ttbr_valid = DART_T8020_TTBR_VALID;
		priv->flush_tlb = apple_dart_t8020_flush_tlb;
	}

	if (device_is_compatible(dev, "apple,t6000-dart") ||
	    device_is_compatible(dev, "apple,t8110-dart"))
		priv->shift = 4;

	priv->dvabase = DART_PAGE_SIZE;
	priv->dvaend = SZ_4G - DART_PAGE_SIZE;

	ret = io_lmb_setup(&priv->io_lmb);
	if (ret)
		return ret;
	ret = io_lmb_add(&priv->io_lmb, priv->dvabase,
			 priv->dvaend - priv->dvabase);
	if (ret) {
		io_lmb_teardown(&priv->io_lmb);
		return -EINVAL;
	}

	/* Disable translations. */
	for (sid = 0; sid < priv->nsid; sid++)
		writel(0, priv->base + DART_TCR(priv, sid));

	/* Remove page tables. */
	for (sid = 0; sid < priv->nsid; sid++) {
		for (i = 0; i < priv->nttbr; i++)
			writel(0, priv->base + DART_TTBR(priv, sid, i));
	}
	ret = priv->flush_tlb(priv);
	if (ret) {
		io_lmb_teardown(&priv->io_lmb);
		return ret;
	}

	params2 = readl(priv->base + DART_PARAMS2);
	if (params2 & DART_PARAMS2_BYPASS_SUPPORT) {
		u32 tcr;

		/* Enable all streams before entering bypass. */
		for (i = 0; i < DIV_ROUND_UP(priv->nsid, 32); i++)
			writel(~0, priv->base + DART_SID_ENABLE(priv, i));

		/*
		 * Verify hardware actually accepts bypass: some DART v2.4
		 * instances advertise BYPASS_SUPPORT in PARAMS2 yet ignore
		 * TCR bypass writes (leaving TCR == 0 and faulting DMA).
		 */
		writel(priv->tcr_bypass, priv->base + DART_TCR(priv, 0));
		tcr = readl(priv->base + DART_TCR(priv, 0));
		if (!(tcr & priv->tcr_bypass_dart)) {
			writel(priv->tcr_bypass_dart,
			       priv->base + DART_TCR(priv, 0));
			tcr = readl(priv->base + DART_TCR(priv, 0));
			if (tcr & priv->tcr_bypass_dart)
				priv->tcr_bypass = priv->tcr_bypass_dart;
		}
		if (tcr & priv->tcr_bypass_dart) {
			for (sid = 1; sid < priv->nsid; sid++)
				writel(priv->tcr_bypass,
				       priv->base + DART_TCR(priv, sid));
			priv->bypass = 1;
			return 0;
		}
		writel(0, priv->base + DART_TCR(priv, 0));
	}

	if (priv->four_level) {
		u32 ttbr, tcr;

		if (priv->ias > 42 || priv->oas < 36 || priv->oas > 42) {
			dev_err(dev, "Unsupported DART address width AS %u -> %u\n",
				priv->ias, priv->oas);
			io_lmb_teardown(&priv->io_lmb);
			return -EINVAL;
		}

		priv->l0 = apple_dart_alloc_pt_page(priv, &priv->l0_pa);
		if (!priv->l0) {
			io_lmb_teardown(&priv->io_lmb);
			return -ENOMEM;
		}

		ttbr = ((priv->l0_pa >> DART_T8110_TTBR_SHIFT) <<
			DART_T8110_TTBR_ADDR_SHIFT) | priv->ttbr_valid;
		for (sid = 0; sid < priv->nsid; sid++)
			writel(ttbr, priv->base + DART_TTBR(priv, sid, 0));

		/* Enable all streams and 4-level translation. */
		for (i = 0; i < DIV_ROUND_UP(priv->nsid, 32); i++)
			writel(~0, priv->base + DART_SID_ENABLE(priv, i));

		tcr = priv->tcr_translate_enable | DART_T8110_TCR_FOUR_LEVEL;
		for (sid = 0; sid < priv->nsid; sid++)
			writel(tcr, priv->base + DART_TCR(priv, sid));

		ret = priv->flush_tlb(priv);
		if (ret) {
			for (sid = 0; sid < priv->nsid; sid++) {
				writel(0, priv->base + DART_TCR(priv, sid));
				writel(0, priv->base + DART_TTBR(priv, sid, 0));
			}
			apple_dart_free_pt_pages(priv);
			io_lmb_teardown(&priv->io_lmb);
			return ret;
		}

		return 0;
	}

	ntte = DIV_ROUND_UP(priv->dvaend, DART_PAGE_SIZE);
	nl2 = DIV_ROUND_UP(ntte, DART_PAGE_SIZE / sizeof(u64));
	nl1 = DIV_ROUND_UP(nl2, DART_PAGE_SIZE / sizeof(u64));
	if (nl1 > priv->nttbr) {
		dev_err(dev, "DART requires %d L1 tables (max %d)\n",
			nl1, priv->nttbr);
		io_lmb_teardown(&priv->io_lmb);
		return -EINVAL;
	}

	priv->l2 = memalign(DART_PAGE_SIZE, (size_t)nl2 * DART_PAGE_SIZE);
	if (!priv->l2) {
		io_lmb_teardown(&priv->io_lmb);
		return -ENOMEM;
	}
	memset(priv->l2, 0, (size_t)nl2 * DART_PAGE_SIZE);
	flush_dcache_range((unsigned long)priv->l2,
			   (unsigned long)priv->l2 +
			   (size_t)nl2 * DART_PAGE_SIZE);

	priv->l1 = memalign(DART_PAGE_SIZE, (size_t)nl1 * DART_PAGE_SIZE);
	if (!priv->l1) {
		free(priv->l2);
		priv->l2 = NULL;
		io_lmb_teardown(&priv->io_lmb);
		return -ENOMEM;
	}
	memset(priv->l1, 0, (size_t)nl1 * DART_PAGE_SIZE);
	l2 = (phys_addr_t)priv->l2;
	for (i = 0; i < nl2; i++) {
		priv->l1[i] = (l2 >> priv->shift) | DART_L1_TABLE;
		l2 += DART_PAGE_SIZE;
	}
	flush_dcache_range((unsigned long)priv->l1,
			   (unsigned long)priv->l1 +
			   (size_t)nl1 * DART_PAGE_SIZE);

	/* Install page tables. */
	for (sid = 0; sid < priv->nsid; sid++) {
		addr = (phys_addr_t)priv->l1;
		for (i = 0; i < nl1; i++) {
			writel(addr >> DART_TTBR_SHIFT | priv->ttbr_valid,
			       priv->base + DART_TTBR(priv, sid, i));
			addr += DART_PAGE_SIZE;
		}
	}
	ret = priv->flush_tlb(priv);
	if (ret) {
		for (sid = 0; sid < priv->nsid; sid++) {
			for (i = 0; i < priv->nttbr; i++)
				writel(0, priv->base + DART_TTBR(priv, sid, i));
		}
		free(priv->l1);
		free(priv->l2);
		priv->l1 = NULL;
		priv->l2 = NULL;
		io_lmb_teardown(&priv->io_lmb);
		return ret;
	}

	/* Enable all streams. */
	for (i = 0; i < DIV_ROUND_UP(priv->nsid, 32); i++)
		writel(~0, priv->base + DART_SID_ENABLE(priv, i));

	/* Enable translations. */
	for (sid = 0; sid < priv->nsid; sid++) {
		writel(priv->tcr_translate_enable,
		       priv->base + DART_TCR(priv, sid));
	}

	return 0;
}

static int apple_dart_remove(struct udevice *dev)
{
	struct apple_dart_priv *priv = dev_get_priv(dev);
	int sid, i;

	if (priv->retained)
		return 0;

	/* Bypass leaves no tables behind that would outlive U-Boot. */
	if (priv->retain_bypass) {
		io_lmb_teardown(&priv->io_lmb);
		return 0;
	}

	/* Disable translations. */
	for (sid = 0; sid < priv->nsid; sid++)
		writel(0, priv->base + DART_TCR(priv, sid));

	/* Remove page tables. */
	for (sid = 0; sid < priv->nsid; sid++) {
		for (i = 0; i < priv->nttbr; i++)
			writel(0, priv->base + DART_TTBR(priv, sid, i));
	}
	i = priv->flush_tlb(priv);

	free(priv->l1);
	free(priv->l2);
	priv->l1 = NULL;
	priv->l2 = NULL;
	apple_dart_free_pt_pages(priv);

	io_lmb_teardown(&priv->io_lmb);

	return i;
}

int apple_dart_retain_bypass(struct udevice *dev)
{
	struct apple_dart_priv *priv;

	if (!dev || dev->driver != DM_DRIVER_GET(apple_dart) ||
	    !device_active(dev))
		return -ENODEV;

	priv = dev_get_priv(dev);
	if (!priv->bypass)
		return -EINVAL;

	priv->retain_bypass = true;
	return 0;
}

int apple_dart_retain_session(struct udevice *dev)
{
	struct apple_dart_priv *priv;

	if (!dev || dev->driver != DM_DRIVER_GET(apple_dart) ||
	    !device_active(dev))
		return -ENODEV;

	priv = dev_get_priv(dev);
	if (!priv->bypass && !(priv->four_level && priv->l0))
		return -EINVAL;

	priv->retain_bypass = true;
	return 0;
}

void apple_dart_release_bypass(struct udevice *dev)
{
	if (dev && dev->driver == DM_DRIVER_GET(apple_dart) && device_active(dev))
		((struct apple_dart_priv *)dev_get_priv(dev))->retain_bypass = false;
}

bool apple_dart_is_bypass(struct udevice *dev)
{
	if (!dev || dev->driver != DM_DRIVER_GET(apple_dart) ||
	    !device_active(dev))
		return false;

	return ((struct apple_dart_priv *)dev_get_priv(dev))->bypass != 0;
}

int apple_dart_map_identity(struct udevice *dev, phys_addr_t paddr, size_t size)
{
	struct apple_dart_priv *priv;
	u64 va_limit;

	if (!dev || dev->driver != DM_DRIVER_GET(apple_dart) ||
	    !device_active(dev))
		return -ENODEV;

	priv = dev_get_priv(dev);
	if (priv->bypass)
		return 0;
	if (!priv->four_level || !priv->l0)
		return -EOPNOTSUPP;
	if (!size || (paddr & DART_PAGE_MASK) || (size & DART_PAGE_MASK))
		return -EINVAL;
	va_limit = 1ULL << (priv->ias < priv->oas ? priv->ias : priv->oas);
	if (paddr >= va_limit || size > va_limit - paddr)
		return -EINVAL;

	return apple_dart_4l_map_range(priv, paddr, paddr, size, NULL);
}

int apple_dart_get_pt_pages(struct udevice *dev, phys_addr_t *pages, int max_pages)
{
	struct apple_dart_priv *priv;
	int i;

	if (!dev || dev->driver != DM_DRIVER_GET(apple_dart) ||
	    !device_active(dev))
		return -ENODEV;

	priv = dev_get_priv(dev);
	if (priv->npt_pages > max_pages)
		return -ENOSPC;
	for (i = 0; i < priv->npt_pages; i++)
		pages[i] = priv->pt_pages[i];
	return priv->npt_pages;
}

/* The four-level root iBoot left for @sid, mapped for the CPU, or NULL. */
static u64 *apple_dart_retained_root(struct apple_dart_priv *priv, u32 sid)
{
	u32 tcr, ttbr;
	phys_addr_t root;
	int i;

	if (!priv->retained || sid >= (u32)priv->nsid)
		return NULL;
	tcr = readl(priv->base + DART_T8110_TCR_BASE + 4 * sid);
	ttbr = readl(priv->base + DART_T8110_TTBR_BASE + 4 * sid);
	if ((tcr & (DART_T8110_TCR_TRANSLATE_ENABLE | DART_T8110_TCR_FOUR_LEVEL |
		    DART_T8110_TCR_BYPASS_DART)) !=
	    (DART_T8110_TCR_TRANSLATE_ENABLE | DART_T8110_TCR_FOUR_LEVEL) ||
	    !(ttbr & DART_T8110_TTBR_VALID))
		return NULL;

	root = (phys_addr_t)(ttbr >> DART_T8110_TTBR_ADDR_SHIFT) << DART_T8110_TTBR_SHIFT;
	for (i = 0; i < CONFIG_NR_DRAM_BANKS && gd->bd->bi_dram[i].size; i++)
		if (root >= gd->bd->bi_dram[i].start &&
		    root - gd->bd->bi_dram[i].start < gd->bd->bi_dram[i].size)
			return (u64 *)root;

	/* iBoot keeps its tables out of the RAM it describes: not mapped yet. */
	mmu_map_region(root, DART_PAGE_SIZE, false);
	return (u64 *)root;
}

static int apple_dart_retained_flush(struct apple_dart_priv *priv, u32 sid)
{
	u32 val, cmd = FIELD_PREP(DART_T8110_TLB_CMD_OP, DART_T8110_TLB_CMD_OP_FLUSH_SID) |
		       FIELD_PREP(DART_T8110_TLB_CMD_STREAM, sid);

	if (priv->version >= 0x0202)
		cmd |= DART_T8110_TLB_CMD_V2;
	dsb();
	writel(cmd, priv->base + DART_T8110_TLB_CMD);
	return readl_poll_timeout(priv->base + DART_T8110_TLB_CMD, val,
				  !(val & DART_T8110_TLB_CMD_BUSY),
				  DART_TLB_FLUSH_TIMEOUT_US);
}

int apple_dart_retained_map(struct udevice *dev, u32 sid, phys_addr_t paddr,
			    size_t size, void *tables)
{
	struct apple_dart_priv *priv;
	u64 *root, *mid = tables, *leaf = tables + DART_PAGE_SIZE;
	size_t slot = (paddr >> 36) & 0x7ff;
	phys_addr_t pa;
	int ret;

	if (!dev || dev->driver != DM_DRIVER_GET(apple_dart) || !device_active(dev))
		return -ENODEV;
	priv = dev_get_priv(dev);
	/* One leaf table: the range must not cross what it covers, 32 MiB. */
	if (!size || ((paddr | size | (ulong)tables) & DART_PAGE_MASK) ||
	    (paddr >> 25) != ((paddr + size - 1) >> 25) ||
	    priv->ias > 47 || ((paddr + size - 1) >> min(priv->ias, priv->oas)))
		return -EINVAL;
	root = apple_dart_retained_root(priv, sid);
	if (!root)
		return -EOPNOTSUPP;
	invalidate_dcache_range((ulong)root, (ulong)root + DART_PAGE_SIZE);
	/* Never replace a translation of the firmware's own. */
	if (READ_ONCE(root[slot]))
		return -EBUSY;

	memset(tables, 0, APPLE_DART_RETAINED_TABLES);
	for (pa = paddr; pa < paddr + size; pa += DART_PAGE_SIZE)
		leaf[(pa >> 14) & 0x7ff] =
			((pa >> DART_T8110_PTE_PADDR_SHIFT) & DART_T8110_PTE_PADDR_MASK) |
			DART_L2_VALID | DART_T8110_PTE_NO_CACHE |
			DART_L2_START(0LL) | DART_L2_END(~0LL);
	mid[(paddr >> 25) & 0x7ff] =
		(((u64)leaf >> DART_T8110_PTE_PADDR_SHIFT) & DART_T8110_PTE_PADDR_MASK) |
		DART_T8110_PTE_VALID;
	flush_dcache_range((ulong)tables, (ulong)tables + APPLE_DART_RETAINED_TABLES);
	dsb();
	WRITE_ONCE(root[slot], (((u64)mid >> DART_T8110_PTE_PADDR_SHIFT) &
				DART_T8110_PTE_PADDR_MASK) | DART_T8110_PTE_VALID);
	flush_dcache_range((ulong)&root[slot & ~7], (ulong)&root[(slot & ~7) + 8]);
	ret = apple_dart_retained_flush(priv, sid);
	if (ret)
		apple_dart_retained_unmap(dev, sid, paddr, tables);
	return ret;
}

void apple_dart_retained_unmap(struct udevice *dev, u32 sid, phys_addr_t paddr,
			       void *tables)
{
	struct apple_dart_priv *priv = dev_get_priv(dev);
	u64 *root = apple_dart_retained_root(priv, sid);
	size_t slot = (paddr >> 36) & 0x7ff;

	/* Only our own entry. */
	if (!root || ((root[slot] & DART_T8110_PTE_PADDR_MASK) <<
		      DART_T8110_PTE_PADDR_SHIFT) != (ulong)tables)
		return;
	WRITE_ONCE(root[slot], 0);
	flush_dcache_range((ulong)&root[slot & ~7], (ulong)&root[(slot & ~7) + 8]);
	if (apple_dart_retained_flush(priv, sid))
		dev_err(dev, "stream %u: TLB flush timed out\n", sid);
}

static const struct udevice_id apple_dart_ids[] = {
	{ .compatible = "apple,t8103-dart" },
	{ .compatible = "apple,t6000-dart" },
	{ .compatible = "apple,t8110-dart" },
	{ /* sentinel */ }
};

U_BOOT_DRIVER(apple_dart) = {
	.name = "apple_dart",
	.id = UCLASS_IOMMU,
	.of_match = apple_dart_ids,
	.priv_auto = sizeof(struct apple_dart_priv),
	.ops = &apple_dart_ops,
	.probe = apple_dart_probe,
	.remove = apple_dart_remove,
	.flags	= DM_FLAG_OS_PREPARE | DM_FLAG_VITAL
};
