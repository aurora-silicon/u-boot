// SPDX-License-Identifier: GPL-2.0+
/*
 * Copyright 2015 Freescale Semiconductor, Inc.
 *
 * DWC3 controller driver
 *
 * Author: Ramneek Mehresh<ramneek.mehresh@freescale.com>
 */

#include <apple_sn201202x.h>
#include <clk.h>
#include <dm.h>
#include <dm/device_compat.h>
#include <generic-phy.h>
#include <log.h>
#include <reset.h>
#include <usb.h>
#include <dwc3-uboot.h>
#include <linux/delay.h>

#include <usb/xhci.h>
#include <asm/io.h>
#include <linux/usb/dwc3.h>
#include <linux/usb/otg.h>

/*
 * How long the PHYs, and then the core, are held in reset. Linux dropped these
 * resets for hosts in 2016, f59dcab17629 ("usb: dwc3: core: improve reset
 * sequence"): xHCI resets the host itself. The T8152 starts four hosts one
 * after another, and 1 ms is what Linux gives a PIPE reset.
 */
#define DWC3_RESET_MS		100
#define DWC3_RESET_T8152_MS	1

struct xhci_dwc3_plat {
	struct clk_bulk clks;
	struct phy_bulk phys;
	struct reset_ctl_bulk resets;
	struct udevice *hpm;	/* T8152: the Type-C port's controller */
	bool port_powered;	/* T8152: the port's partner has its power */
};

void dwc3_set_mode(struct dwc3 *dwc3_reg, u32 mode)
{
	clrsetbits_le32(&dwc3_reg->g_ctl,
			DWC3_GCTL_PRTCAPDIR(DWC3_GCTL_PRTCAP_OTG),
			DWC3_GCTL_PRTCAPDIR(mode));
}

static void dwc3_phy_reset(struct dwc3 *dwc3_reg, unsigned int wait_ms)
{
	/* Assert USB3 PHY reset */
	setbits_le32(&dwc3_reg->g_usb3pipectl[0], DWC3_GUSB3PIPECTL_PHYSOFTRST);

	/* Assert USB2 PHY reset */
	setbits_le32(&dwc3_reg->g_usb2phycfg, DWC3_GUSB2PHYCFG_PHYSOFTRST);

	mdelay(wait_ms);

	/* Clear USB3 PHY reset */
	clrbits_le32(&dwc3_reg->g_usb3pipectl[0], DWC3_GUSB3PIPECTL_PHYSOFTRST);

	/* Clear USB2 PHY reset */
	clrbits_le32(&dwc3_reg->g_usb2phycfg, DWC3_GUSB2PHYCFG_PHYSOFTRST);
}

static void dwc3_core_soft_reset_wait(struct dwc3 *dwc3_reg,
				      unsigned int wait_ms)
{
	/* Before Resetting PHY, put Core in Reset */
	setbits_le32(&dwc3_reg->g_ctl, DWC3_GCTL_CORESOFTRESET);

	/* reset USB3 phy - if required */
	dwc3_phy_reset(dwc3_reg, wait_ms);

	mdelay(wait_ms);

	/* After PHYs are stable we can take Core out of reset state */
	clrbits_le32(&dwc3_reg->g_ctl, DWC3_GCTL_CORESOFTRESET);
}

void dwc3_core_soft_reset(struct dwc3 *dwc3_reg)
{
	dwc3_core_soft_reset_wait(dwc3_reg, DWC3_RESET_MS);
}

static int dwc3_core_init_wait(struct dwc3 *dwc3_reg, unsigned int wait_ms)
{
	u32 reg;
	u32 revision;
	unsigned int dwc3_hwparams1;

	revision = readl(&dwc3_reg->g_snpsid);
	/* This should read as U3 followed by revision number */
	if ((revision & DWC3_GSNPSID_MASK) != 0x55330000 &&
	    (revision & DWC3_GSNPSID_MASK) != 0x33310000) {
		puts("this is not a DesignWare USB3 DRD Core\n");
		return -1;
	}

	dwc3_core_soft_reset_wait(dwc3_reg, wait_ms);

	dwc3_hwparams1 = readl(&dwc3_reg->g_hwparams1);

	reg = readl(&dwc3_reg->g_ctl);
	reg &= ~DWC3_GCTL_SCALEDOWN_MASK;
	reg &= ~DWC3_GCTL_DISSCRAMBLE;
	switch (DWC3_GHWPARAMS1_EN_PWROPT(dwc3_hwparams1)) {
	case DWC3_GHWPARAMS1_EN_PWROPT_CLK:
		reg &= ~DWC3_GCTL_DSBLCLKGTNG;
		break;
	default:
		debug("No power optimization available\n");
	}

	/*
	 * WORKAROUND: DWC3 revisions <1.90a have a bug
	 * where the device can fail to connect at SuperSpeed
	 * and falls back to high-speed mode which causes
	 * the device to enter a Connect/Disconnect loop
	 */
	if ((revision & DWC3_REVISION_MASK) < 0x190a)
		reg |= DWC3_GCTL_U2RSTECN;

	writel(reg, &dwc3_reg->g_ctl);

	return 0;
}

int dwc3_core_init(struct dwc3 *dwc3_reg)
{
	return dwc3_core_init_wait(dwc3_reg, DWC3_RESET_MS);
}

void dwc3_set_fladj(struct dwc3 *dwc3_reg, u32 val)
{
	setbits_le32(&dwc3_reg->g_fladj, GFLADJ_30MHZ_REG_SEL |
			GFLADJ_30MHZ(val));
}

#if CONFIG_IS_ENABLED(DM_USB)
static int xhci_dwc3_reset_init(struct udevice *dev,
				struct xhci_dwc3_plat *plat)
{
	int ret;

	ret = reset_get_bulk(dev, &plat->resets);
	if (ret == -ENOTSUPP || ret == -ENOENT)
		return 0;
	else if (ret)
		return ret;

	ret = reset_deassert_bulk(&plat->resets);
	if (ret) {
		reset_release_bulk(&plat->resets);
		return ret;
	}

	return 0;
}

static int xhci_dwc3_clk_init(struct udevice *dev,
			      struct xhci_dwc3_plat *plat)
{
	int ret;

	ret = clk_get_bulk(dev, &plat->clks);
	if (ret == -ENOSYS || ret == -ENOENT)
		return 0;
	if (ret)
		return ret;

	ret = clk_enable_bulk(&plat->clks);
	if (ret) {
		clk_release_bulk(&plat->clks);
		return ret;
	}

	return 0;
}

static int xhci_dwc3_probe(struct udevice *dev)
{
	struct xhci_hcor *hcor;
	struct xhci_hccr *hccr;
	struct dwc3 *dwc3_reg;
	enum usb_dr_mode dr_mode;
	struct xhci_dwc3_plat *plat = dev_get_plat(dev);
	const char *phy;
	u32 reg;
	int ret;

	ret = xhci_dwc3_reset_init(dev, plat);
	if (ret)
		return ret;

	ret = xhci_dwc3_clk_init(dev, plat);
	if (ret)
		return ret;

	hccr = (struct xhci_hccr *)((uintptr_t)dev_remap_addr(dev));
	hcor = (struct xhci_hcor *)((uintptr_t)hccr +
			HC_LENGTH(xhci_readl(&(hccr)->cr_capbase)));

	ret = dwc3_setup_phy(dev, &plat->phys);
	if (ret && (ret != -ENOTSUPP))
		return ret;

	dwc3_reg = (struct dwc3 *)((char *)(hccr) + DWC3_REG_OFFSET);

	dwc3_core_init_wait(dwc3_reg,
			    device_is_compatible(dev, "apple,t8152-dwc3") ?
			    DWC3_RESET_T8152_MS : DWC3_RESET_MS);

	/* Set dwc3 usb2 phy config */
	reg = readl(&dwc3_reg->g_usb2phycfg[0]);

	phy = dev_read_string(dev, "phy_type");
	if (phy && strcmp(phy, "utmi_wide") == 0) {
		reg |= DWC3_GUSB2PHYCFG_PHYIF;
		reg &= ~DWC3_GUSB2PHYCFG_USBTRDTIM_MASK;
		reg |= DWC3_GUSB2PHYCFG_USBTRDTIM_16BIT;
	}

	if (dev_read_bool(dev, "snps,dis_enblslpm_quirk"))
		reg &= ~DWC3_GUSB2PHYCFG_ENBLSLPM;

	if (dev_read_bool(dev, "snps,dis-u2-freeclk-exists-quirk"))
		reg &= ~DWC3_GUSB2PHYCFG_U2_FREECLK_EXISTS;

	if (dev_read_bool(dev, "snps,dis_u2_susphy_quirk"))
		reg &= ~DWC3_GUSB2PHYCFG_SUSPHY;

	writel(reg, &dwc3_reg->g_usb2phycfg[0]);

	dr_mode = usb_get_dr_mode(dev_ofnode(dev));
	if (dr_mode == USB_DR_MODE_OTG &&
	    dev_read_bool(dev, "usb-role-switch")) {
		dr_mode = usb_get_role_switch_default_mode(dev_ofnode(dev));
		if (dr_mode == USB_DR_MODE_UNKNOWN)
			dr_mode = USB_DR_MODE_OTG;
	}
	if (dr_mode == USB_DR_MODE_UNKNOWN)
		/* by default set dual role mode to HOST */
		dr_mode = USB_DR_MODE_HOST;

	dwc3_set_mode(dwc3_reg, dr_mode);

	return xhci_register(dev, hccr, hcor);
}

static int xhci_dwc3_remove(struct udevice *dev)
{
	struct xhci_dwc3_plat *plat = dev_get_plat(dev);
	int ret;

	ret = xhci_deregister(dev);
	plat->port_powered = false;

	dwc3_shutdown_phy(dev, &plat->phys);

	clk_release_bulk(&plat->clks);

	reset_release_bulk(&plat->resets);

	return ret;
}

static const struct udevice_id xhci_dwc3_ids[] = {
	{ .compatible = "apple,t8103-dwc3" },
	{ .compatible = "snps,dwc3" },
	{ }
};

U_BOOT_DRIVER(xhci_dwc3) = {
	.name = "xhci-dwc3",
	.id = UCLASS_USB,
	.of_match = xhci_dwc3_ids,
	.probe = xhci_dwc3_probe,
	.remove = xhci_dwc3_remove,
	.ops = &xhci_usb_ops,
	.priv_auto	= sizeof(struct xhci_ctrl),
	.plat_auto	= sizeof(struct xhci_dwc3_plat),
	.flags = DM_FLAG_OS_PREPARE | DM_FLAG_ALLOC_PRIV_DMA,
};

#if IS_ENABLED(CONFIG_APPLE_SN201202X)
/*
 * A T8152 Type-C port: the partner's power comes from the port controller,
 * which the firmware before U-Boot leaves in its boot power state, where the
 * partner has none. The host powers the partner when it powers its root port,
 * which the hub code does as it starts to scan this bus, so the partner starts
 * with a host that is looking at it, however long the other hosts take.
 *
 * The attach resets the port's eUSB2 repeater, after which the PHY reports no
 * partner until it is reset (apple_atcphy_t8152_usb2_reset()).
 */
static void xhci_dwc3_t8152_port_power(struct udevice *dev)
{
	struct xhci_dwc3_plat *plat = dev_get_plat(dev);
	struct usb_bus_priv *priv = dev_get_uclass_priv(dev);
	int ret, i;

	ret = apple_sn201202x_host_power(plat->hpm);
	priv->no_device = ret == APPLE_SN201202X_EMPTY;
	if (ret < 0) {
		dev_warn(dev, "port controller not taken to S0 (%d)\n", ret);
		return;
	}
	if (ret != APPLE_SN201202X_ATTACHED)
		return;

	for (i = 0; i < plat->phys.count; i++) {
		ret = generic_phy_reset(&plat->phys.phys[i]);
		if (ret)
			dev_warn(dev, "USB2 PHY not reset (%d)\n", ret);
	}
}

static int xhci_dwc3_t8152_control(struct udevice *dev, struct usb_device *udev,
				   unsigned long pipe, void *buffer, int length,
				   struct devrequest *setup)
{
	struct xhci_dwc3_plat *plat = dev_get_plat(dev);
	struct xhci_ctrl *ctrl = dev_get_priv(dev);

	if (plat->hpm && !plat->port_powered &&
	    usb_pipedevice(pipe) == ctrl->rootdev &&
	    setup->request == USB_REQ_SET_FEATURE &&
	    setup->requesttype == (USB_DIR_OUT | USB_RT_PORT) &&
	    le16_to_cpu(setup->value) == USB_PORT_FEAT_POWER) {
		plat->port_powered = true;
		xhci_dwc3_t8152_port_power(dev);
	}

	return xhci_usb_ops.control(dev, udev, pipe, buffer, length, setup);
}

/*
 * The hosts are probed one at a time but scanned in parallel, so the
 * controller, and the bus it shares with the others, is probed here.
 */
static int xhci_dwc3_t8152_probe(struct udevice *dev)
{
	struct xhci_dwc3_plat *plat = dev_get_plat(dev);
	struct ofnode_phandle_args phy;
	int ret;

	plat->hpm = NULL;
	ret = dev_read_phandle_with_args(dev, "phys", "#phy-cells", 0, 0, &phy);
	if (!ret)
		ret = apple_sn201202x_get_by_phy(phy.node, &plat->hpm);
	/* No controller in the device tree: a port behind a fixed hub */
	if (ret && ret != -ENOENT)
		dev_warn(dev, "no port controller (%d)\n", ret);

	return xhci_dwc3_probe(dev);
}

/*
 * The kernel's port controller driver powers the partner when its own host is
 * about to run, if it finds the controller in its boot power state.
 */
static int xhci_dwc3_t8152_remove(struct udevice *dev)
{
	struct xhci_dwc3_plat *plat = dev_get_plat(dev);
	int ret, err;

	ret = xhci_dwc3_remove(dev);
	if (plat->hpm) {
		err = apple_sn201202x_host_power_off(plat->hpm);
		if (err)
			dev_warn(dev, "port controller left in S0 (%d)\n", err);
	}

	return ret;
}

static struct dm_usb_ops xhci_dwc3_t8152_ops;

static int xhci_dwc3_t8152_bind(struct udevice *dev)
{
	xhci_dwc3_t8152_ops = xhci_usb_ops;
	xhci_dwc3_t8152_ops.control = xhci_dwc3_t8152_control;

	return 0;
}

#define XHCI_DWC3_T8152_OPS	(&xhci_dwc3_t8152_ops)
#define XHCI_DWC3_T8152_BIND	xhci_dwc3_t8152_bind
#define XHCI_DWC3_T8152_PROBE	xhci_dwc3_t8152_probe
#define XHCI_DWC3_T8152_REMOVE	xhci_dwc3_t8152_remove
#else
#define XHCI_DWC3_T8152_OPS	(&xhci_usb_ops)
#define XHCI_DWC3_T8152_BIND	NULL
#define XHCI_DWC3_T8152_PROBE	xhci_dwc3_probe
#define XHCI_DWC3_T8152_REMOVE	xhci_dwc3_remove
#endif

static const struct udevice_id xhci_dwc3_t8152_ids[] = {
	{ .compatible = "apple,t8152-dwc3" },
	{ .compatible = "apple,t6050-dwc3" },
	{ }
};

U_BOOT_DRIVER(xhci_dwc3_t8152) = {
	.name = "xhci-dwc3-t8152",
	.id = UCLASS_USB,
	.of_match = xhci_dwc3_t8152_ids,
	.bind = XHCI_DWC3_T8152_BIND,
	.probe = XHCI_DWC3_T8152_PROBE,
	.remove = XHCI_DWC3_T8152_REMOVE,
	.ops = XHCI_DWC3_T8152_OPS,
	.priv_auto	= sizeof(struct xhci_ctrl),
	.plat_auto	= sizeof(struct xhci_dwc3_plat),
	.flags = DM_FLAG_OS_PREPARE | DM_FLAG_ALLOC_PRIV_DMA,
};
#endif
