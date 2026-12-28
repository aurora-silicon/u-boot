// SPDX-License-Identifier: GPL-2.0+
/*
 * Apple DWC3 host with a stopped-PHY USB2 role latch. Use the USB2 path
 * only. Type-C negotiation and SuperSpeed routing belong to the OS.
 */

#include <apple_sn201202x.h>
#include <dm.h>
#include <generic-phy.h>
#include <reset.h>
#include <usb.h>
#include <dwc3-uboot.h>
#include <usb/xhci.h>
#include <asm/arch/dart.h>
#include <asm/io.h>
#include <dm/device_compat.h>
#include <dt-bindings/phy/phy.h>
#include <linux/usb/dwc3.h>
#include <linux/usb/otg.h>

struct apple_xhci_plat {
	struct reset_ctl reset;
	struct phy_bulk phys;
};

/*
 * dev_iommu_enable() probes all providers but dev_iommu_dma_map() uses
 * only the last one. Two streams on one DART share its page tables.
 * Distinct DARTs can share the xHCI buffers only if both already use
 * physical addresses. Don't change the mode chosen by the DART driver.
 */
static int apple_xhci_check_dma(struct udevice *dev)
{
	struct ofnode_phandle_args args;
	struct udevice *first;
	int count, ret;

	count = dev_count_phandle_with_args(dev, "iommus", "#iommu-cells", 0);
	if (count < 1 || count > 2 || !dev->iommu)
		return -EINVAL;
	if (count == 1)
		return 0;

	ret = dev_read_phandle_with_args(dev, "iommus", "#iommu-cells", 0, 0,
					 &args);
	if (ret)
		return ret;
	ret = uclass_get_device_by_ofnode(UCLASS_IOMMU, args.node, &first);
	if (ret)
		return ret;
	/* The M4 Pro and Max have one DART per stream, mapped in lockstep. */
	if (device_is_compatible(dev, "apple,t6040-dwc3") &&
	    dev->num_iommus == count)
		return 0;
	if (first != dev->iommu &&
	    (!apple_dart_is_bypass(first) || !apple_dart_is_bypass(dev->iommu))) {
		dev_err(dev, "Cannot share DMA mappings across separate DARTs\n");
		return -EOPNOTSUPP;
	}

	return 0;
}

/* A fixed hub has a different host field and no Type-C role change. */
static int apple_xhci_check_port(struct udevice *dev)
{
	struct ofnode_phandle_args rst, phy;
	ofnode node = dev_ofnode(dev), child;
	bool t6040 = device_is_compatible(dev, "apple,t6040-dwc3");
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
	    phy.args_count != 1 || phy.args[0] != PHY_TYPE_USB2)
		return -EINVAL;
	if (t6040) {
		if (!ofnode_device_is_compatible(phy.node, "apple,t6040-atcphy") ||
		    ofnode_device_is_compatible(phy.node, "apple,t6032-atcphy"))
			return -EINVAL;
	} else if (!ofnode_device_is_compatible(phy.node, "apple,t8132-atcphy")) {
		return -EINVAL;
	}

	return 0;
}

/*
 * The stage before U-Boot leaves the port controllers of the M4 Pro and M4 Max
 * asleep. Wake that of this port and let its partner attach and settle before
 * the PHY starts, as Linux does: the attach resets the eUSB2 repeater between
 * the two, and a PHY that starts too early after it sees no device.
 * A port whose controller does not answer is started all the same.
 */
static void apple_xhci_wake_port(struct udevice *dev)
{
	struct ofnode_phandle_args phy;
	struct udevice *hpm;
	int ret;

	if (!IS_ENABLED(CONFIG_APPLE_SN201202X) ||
	    !device_is_compatible(dev, "apple,t6040-dwc3"))
		return;

	ret = dev_read_phandle_with_args(dev, "phys", "#phy-cells", 0, 0, &phy);
	if (!ret)
		ret = apple_sn201202x_get_by_phy(phy.node, &hpm);
	if (!ret)
		ret = apple_sn201202x_host_attach(hpm);
	if (ret < 0)
		dev_warn(dev, "port controller not woken (%d)\n", ret);
}

static int apple_xhci_probe(struct udevice *dev)
{
	struct apple_xhci_plat *plat = dev_get_plat(dev);
	struct xhci_ctrl *ctrl;
	struct xhci_hccr *hccr;
	struct xhci_hcor *hcor;
	struct dwc3 *core;
	fdt_size_t size;
	u32 caplen;
	int ret;

	ret = apple_xhci_check_port(dev);
	if (ret)
		return ret;
	ret = apple_xhci_check_dma(dev);
	if (ret)
		return ret;
	hccr = dev_read_addr_size_name_ptr(dev, "dwc3-core", &size);
	if (!hccr || !IS_ALIGNED((uintptr_t)hccr, sizeof(u32)) ||
	    size < DWC3_REG_OFFSET + offsetof(struct dwc3, g_txfifosiz))
		return -EINVAL;

	ret = reset_get_by_index(dev, 0, &plat->reset);
	if (ret)
		return ret;

	apple_xhci_wake_port(dev);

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
	/*
	 * A failed start can leave the rings mapped. Both a partial
	 * xhci_mem_init() unwind and xhci_cleanup() clear dcbaa.
	 * Reclaim remaining buffers only once DWC3 is in reset.
	 */
	ctrl = dev_get_priv(dev);
	if (!reset_assert(&plat->reset) && ctrl->dcbaa)
		xhci_cleanup(ctrl);
free_reset:
	reset_free(&plat->reset);
	return ret;
}

/*
 * Always succeed. An error would keep the device active and end the removal
 * of the devices behind it. The second pass before the OS starts would then
 * come here again, for a controller whose rings are already gone.
 */
static int apple_xhci_remove(struct udevice *dev)
{
	struct apple_xhci_plat *plat = dev_get_plat(dev);
	struct xhci_ctrl *ctrl = dev_get_priv(dev);
	int ret, err;
	bool forced_reset;

	/* Keep the rings mapped until xHCI or its external reset stops DMA. */
	ret = xhci_stop(ctrl);
	forced_reset = ret != 0;
	if (forced_reset) {
		dev_warn(dev, "xHCI stop failed (%d), asserting DWC3 reset\n", ret);
		ret = reset_assert(&plat->reset);
		if (ret) {
			dev_err(dev, "DWC3 reset failed (%d), keeping its rings\n", ret);
			reset_free(&plat->reset);
			return 0;
		}
	}

	xhci_cleanup(ctrl);
	ret = dwc3_shutdown_phy(dev, &plat->phys);
	if (forced_reset)
		err = reset_free(&plat->reset);
	else
		err = reset_release_all(&plat->reset, 1);
	if (ret || err)
		dev_err(dev, "port did not stop cleanly (PHY %d, reset %d)\n",
			ret, err);

	return 0;
}

static const struct udevice_id apple_xhci_ids[] = {
	{ .compatible = "apple,t8132-dwc3" },
	{ .compatible = "apple,t6040-dwc3" },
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
