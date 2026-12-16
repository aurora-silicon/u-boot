// SPDX-License-Identifier: GPL-2.0+
/*
 * Apple DWC3 host with a stopped-PHY USB2 role latch. Use the USB2 path
 * only. Type-C negotiation and SuperSpeed routing belong to the OS.
 */

#include <dm.h>
#include <generic-phy.h>
#include <reset.h>
#include <usb.h>
#include <dwc3-uboot.h>
#include <usb/xhci.h>
#include <asm/io.h>
#include <dt-bindings/phy/phy.h>
#include <linux/usb/dwc3.h>
#include <linux/usb/otg.h>

struct apple_xhci_plat {
	struct reset_ctl reset;
	struct phy_bulk phys;
};

/* A fixed hub has a different host field and no Type-C role change. */
static int apple_xhci_check_port(struct udevice *dev)
{
	struct ofnode_phandle_args rst, phy;
	ofnode node = dev_ofnode(dev), child;
	int index, ret;

	if (usb_get_dr_mode(node) != USB_DR_MODE_OTG ||
	    !dev_read_bool(dev, "usb-role-switch") ||
	    usb_get_role_switch_default_mode(node) != USB_DR_MODE_HOST)
		return -ENODEV;

	ofnode_for_each_subnode(child, node) {
		if (ofnode_is_enabled(child) && ofnode_name_eq(child, "hub"))
			return -ENODEV;
	}

	/* The reset provider must be the same PHY that latches the role. */
	ret = dev_read_phandle_with_args(dev, "resets", "#reset-cells", 0, 0, &rst);
	if (ret)
		return ret;
	index = dev_read_stringlist_search(dev, "phy-names", "usb2-phy");
	if (index < 0)
		return index;
	ret = dev_read_phandle_with_args(dev, "phys", "#phy-cells", 0, index, &phy);
	if (ret)
		return ret;
	if (!ofnode_equal(rst.node, phy.node) || rst.args_count ||
	    phy.args_count != 1 || phy.args[0] != PHY_TYPE_USB2 ||
	    !ofnode_device_is_compatible(phy.node, "apple,t8132-atcphy"))
		return -EINVAL;

	return 0;
}

static int apple_xhci_probe(struct udevice *dev)
{
	struct apple_xhci_plat *plat = dev_get_plat(dev);
	struct xhci_hccr *hccr;
	struct xhci_hcor *hcor;
	struct dwc3 *core;
	fdt_size_t size;
	u32 caplen;
	int ret;

	ret = apple_xhci_check_port(dev);
	if (ret)
		return ret;
	hccr = dev_read_addr_size_name_ptr(dev, "dwc3-core", &size);
	if (!hccr || !IS_ALIGNED((uintptr_t)hccr, sizeof(u32)) ||
	    size < DWC3_REG_OFFSET + offsetof(struct dwc3, g_txfifosiz))
		return -EINVAL;

	ret = reset_get_by_index(dev, 0, &plat->reset);
	if (ret)
		return ret;

	/* Stop inherited state on every start, including after usb stop. */
	ret = reset_assert(&plat->reset);
	if (ret)
		goto free_reset;
	ret = reset_deassert(&plat->reset);
	if (ret)
		goto assert_reset;
	ret = dwc3_setup_phy(dev, &plat->phys);
	if (ret)
		goto assert_reset;

	core = (void *)hccr + DWC3_REG_OFFSET;
	ret = dwc3_core_init(core);
	if (ret)
		goto shutdown;
	dwc3_set_mode(core, DWC3_GCTL_PRTCAP_HOST);
	caplen = HC_LENGTH(xhci_readl(&hccr->cr_capbase));
	if (caplen < sizeof(*hccr) || !IS_ALIGNED(caplen, sizeof(u32))) {
		ret = -ENODEV;
		goto shutdown;
	}
	hcor = (void *)hccr + caplen;
	ret = xhci_register(dev, hccr, hcor);
	if (!ret)
		return 0;

shutdown:
	dwc3_shutdown_phy(dev, &plat->phys);
assert_reset:
	reset_assert(&plat->reset);
free_reset:
	reset_free(&plat->reset);
	return ret;
}

static int apple_xhci_remove(struct udevice *dev)
{
	struct apple_xhci_plat *plat = dev_get_plat(dev);
	int ret, err;

	/* Stop xHCI while its registers and DART mappings are still live. */
	ret = xhci_deregister(dev);
	if (ret)
		return ret;
	ret = dwc3_shutdown_phy(dev, &plat->phys);
	err = reset_release_all(&plat->reset, 1);

	return ret ? ret : err;
}

static const struct udevice_id apple_xhci_ids[] = {
	{ .compatible = "apple,t8132-dwc3" },
	{ }
};

U_BOOT_DRIVER(apple_xhci) = {
	.name = "apple-xhci",
	.id = UCLASS_USB,
	.of_match = apple_xhci_ids,
	.probe = apple_xhci_probe,
	.remove = apple_xhci_remove,
	.ops = &xhci_usb_ops,
	.priv_auto = sizeof(struct xhci_ctrl),
	.plat_auto = sizeof(struct apple_xhci_plat),
	.flags = DM_FLAG_ALLOC_PRIV_DMA | DM_FLAG_ACTIVE_DMA,
};
