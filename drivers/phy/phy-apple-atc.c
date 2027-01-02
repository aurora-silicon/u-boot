// SPDX-License-Identifier: GPL-2.0+ AND BSD-2-Clause
/*
 * Copyright (C) 2022 Mark Kettenis <kettenis@openbsd.org>
 *
 * Copyright (C) The Asahi Linux Contributors
 *
 * The T8140 and T8132 USB2 register definitions and power sequences are derived
 * from the Linux Apple Type-C PHY driver (drivers/phy/apple/atc.c, author Sven
 * Peter), used under the BSD-2-Clause licence, and from the Aurora Silicon USB2
 * additions to that driver. See Licenses/bsd-2-clause.txt for the redistribution
 * conditions and disclaimer, which also apply to binary distributions.
 */

#include <dm.h>
#include <dm/device-internal.h>
#include <dm/device_compat.h>
#include <generic-phy.h>
#include <power-domain.h>
#include <reset-uclass.h>
#include <asm/io.h>
#include <dt-bindings/phy/phy.h>
#include <linux/bitfield.h>
#include <linux/delay.h>
#include <linux/iopoll.h>

/* Core */
#define ACIOPHY_CFG0			0x08
#define  ACIOPHY_CFG0_COMMON_BIG	BIT(0)
#define  ACIOPHY_CFG0_COMMON_BIG_OV	BIT(1)
#define  ACIOPHY_CFG0_COMMON_SMALL	BIT(2)
#define  ACIOPHY_CFG0_COMMON_SMALL_OV	BIT(3)
#define  ACIOPHY_CFG0_COMMON_CLAMP	BIT(4)
#define  ACIOPHY_CFG0_COMMON_CLAMP_OV	BIT(5)
#define ACIOPHY_LANE_MODE_T8122		0x60
#define  ACIOPHY_LANE_MODE_RX0		GENMASK(2, 0)
#define  ACIOPHY_LANE_MODE_TX0		GENMASK(5, 3)
#define  ACIOPHY_LANE_MODE_RX1		GENMASK(8, 6)
#define  ACIOPHY_LANE_MODE_TX1		GENMASK(11, 9)
#define  ACIOPHY_LANE_MODE_OFF		3
#define ACIOPHY_CROSSBAR_T8122		0x64
#define  ACIOPHY_CROSSBAR_PROTOCOL	GENMASK(4, 0)
#define  ACIOPHY_CROSSBAR_PROTOCOL_USB3	0xa
#define  ACIOPHY_CROSSBAR_DP_SINGLE_PMA	GENMASK(16, 5)
#define  ACIOPHY_CROSSBAR_DP_BOTH_PMA	BIT(17)
#define AUS_COMMON_DIG_RCAL1		0x804
#define  AUS_COMMON_DIG_RCAL1_ALL_CODES_DONE BIT(0)
#define AUS_COMMON_SHIM_BLK_BIAS_REG	0x0a00
#define  AUS_COMMON_SHIM_BLK_BIAS_REG_BGBIAS_OV BIT(1)
#define ATCPHY_EVT_USB2_CTL		0x0
#define  ATCPHY_EVT_USB2_CTL_EVT_EN	BIT(0)
#define  ATCPHY_EVT_USB2_CTL_LOAD_CNT	BIT(3)
#define ATCPHY_POWER_CTRL		0x20000
#define ATCPHY_POWER_STAT		0x20004
#define  ATCPHY_POWER_SLEEP_SMALL	BIT(0)
#define  ATCPHY_POWER_SLEEP_BIG		BIT(1)
#define  ATCPHY_POWER_CLAMP_EN		BIT(2)
#define  ATCPHY_POWER_APB_RESET_N	BIT(3)
#define  ATCPHY_POWER_PHY_RESET_N	BIT(4)
#define ATCPHY_MISC			0x20008
#define  ATCPHY_MISC_RESET_N		BIT(0)
#define  ATCPHY_MISC_LANE_SWAP		BIT(2)

/* Pipe handler */
#define PIPEHANDLER_OVERRIDE		0x00
#define  PIPEHANDLER_OVERRIDE_RXVALID	BIT(0)
#define  PIPEHANDLER_OVERRIDE_RXDETECT	BIT(2)
#define PIPEHANDLER_OVERRIDE_VALUES	0x04
#define  PIPEHANDLER_OVERRIDE_VAL_RXDETECT0 BIT(1)
#define  PIPEHANDLER_OVERRIDE_VAL_RXDETECT1 BIT(2)
#define PIPEHANDLER_MUX_CTRL		0x0c
#define  PIPEHANDLER_MUX_CTRL_CLK	GENMASK(5, 3)
#define  PIPEHANDLER_MUX_CTRL_DATA	GENMASK(2, 0)
#define  PIPEHANDLER_MUX_CTRL_CLK_OFF	0
#define  PIPEHANDLER_MUX_CTRL_CLK_DUMMY	4
#define  PIPEHANDLER_MUX_CTRL_DATA_DUMMY 2
#define PIPEHANDLER_AON_GEN		0x1c
#define  PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN BIT(4)
#define  PIPEHANDLER_AON_GEN_DWC3_RESET_N BIT(0)
#define PIPEHANDLER_NONSELECTED_OVERRIDE 0x20
#define  PIPEHANDLER_DUMMY_PHY_EN	BIT(15)

#define PIPEHANDLER_USB2_CONFIG		0x44
#define  PIPEHANDLER_USB2_CONFIG_EN	BIT(2)

/* USB2 PHY */
#define USB2PHY_USBCTL			0x00
#define  USB2PHY_USBCTL_USB_MODE	0x7
#define  USB2PHY_USBCTL_RUN		2
#define  USB2PHY_USBCTL_ISOLATION	4
#define USB2PHY_CTL			0x04
#define  USB2PHY_CTL_RESET		BIT(0)
#define  USB2PHY_CTL_PORT_RESET		BIT(1)
#define  USB2PHY_CTL_APB_RESET_N	BIT(2)
#define  USB2PHY_CTL_SIDDQ		BIT(3)
#define USB2PHY_SIG			0x08
#define  USB2PHY_SIG_VBUSDET_FORCE_VAL	BIT(0)
#define  USB2PHY_SIG_VBUSDET_FORCE_EN	BIT(1)
#define  USB2PHY_SIG_VBUSVLDEXT_FORCE_VAL BIT(2)
#define  USB2PHY_SIG_VBUSVLDEXT_FORCE_EN BIT(3)
#define  USB2PHY_SIG_HOST_0		BIT(12)
#define  USB2PHY_SIG_HOST_1		BIT(13)
#define  USB2PHY_SIG_HOST_2		BIT(14)
#define  USB2PHY_SIG_HOST		(USB2PHY_SIG_HOST_0 | \
					 USB2PHY_SIG_HOST_1 | \
					 USB2PHY_SIG_HOST_2)
#define  USB2PHY_SIG_HOST_T8132		GENMASK(6, 4)
#define USB2PHY_CFG0			0x10
#define USB2PHY_CFG1			0x14
#define USB2PHY_CFG2			0x18
#define USB2PHY_MISCTUNE		0x1c
#define  USB2PHY_MISCTUNE_APBCLK_GATE_OFF BIT(29)
#define  USB2PHY_MISCTUNE_REFCLK_GATE_OFF BIT(30)

/* USB2 event block (T8152 and T6040: its own register range) */
#define USB2EVT_CTL			0x00
#define  USB2EVT_CTL_EVT_EN		BIT(0)
#define  USB2EVT_CTL_LOAD_CNT		BIT(3)
#define USB2EVT_UTMI_CNT		0x20

/*
 * Wait between releasing the USB2 PHY resets and setting USBCTL_RUN on the
 * A18 Pro, for the eUSB2 repeater between the PHY and the board's fixed hub.
 * No ready or lock bit is known for the repeater, so this is a fixed wait:
 * 5 ms is the interval the J700 bring-up used, unchanged in the Aurora Linux
 * driver (aurora-silicon/linux deb9dad18a0d), and it has not been narrowed
 * down.  Tracked in aurora-silicon/u-boot#61: find the repeater's ready
 * indication or measure the minimum before shortening it.
 */
#define ATCPHY_T8140_EUSB2_SETTLE_MS	5

struct apple_atcphy_priv {
	bool usb2_only;		/* A18 Pro: USB2 through a fixed hub */
	bool direct_usb2;	/* Direct Type-C: stopped-PHY USB2 host latch */
	void __iomem *core;
	void __iomem *pipehandler;
	void __iomem *usb2phy;
	void __iomem *usb2evt;		/* T8152, T6040 */
	fdt_size_t usb2phy_size;	/* T6040 */
	void __iomem *usb2phy_reg;
	fdt_size_t usb2phy_reg_size;
	bool powered;		/* May be powered; false only after full shutdown */
	bool configured;	/* Core and dummy path are safe for fast restart */
};

static void mask32(void __iomem *reg, u32 mask, u32 set)
{
	writel((readl(reg) & ~mask) | set, reg);
}

static void set32(void __iomem *reg, u32 set)
{
	mask32(reg, 0, set);
}

static void clear32(void __iomem *reg, u32 clear)
{
	mask32(reg, clear, 0);
}

/* Apply an "apple,tunable-*" property: <offset mask value> triplets. */
static int atcphy_apply_tunable(struct udevice *dev, void __iomem *regs,
				fdt_size_t size, const char *name)
{
	const fdt32_t *p;
	int len, i;

	p = dev_read_prop(dev, name, &len);
	if (!p)
		return -ENOENT;
	if (len <= 0 || len % (3 * sizeof(*p)) || size < sizeof(u32) ||
	    !regs || (uintptr_t)regs % sizeof(u32))
		return -EINVAL;

	/* Validate the entire property before changing any register. */
	for (i = 0; i < len / 4; i += 3) {
		u32 off = fdt32_to_cpu(p[i]);

		if (off % sizeof(u32) || off > size - sizeof(u32))
			return -EINVAL;
	}

	for (i = 0; i < len / 4; i += 3) {
		u32 off = fdt32_to_cpu(p[i]);

		mask32(regs + off, fdt32_to_cpu(p[i + 1]),
		       fdt32_to_cpu(p[i + 2]));
	}

	return 0;
}

static void atcphy_dwc3_reset_assert(struct apple_atcphy_priv *priv)
{
	clear32(priv->pipehandler + PIPEHANDLER_AON_GEN,
		PIPEHANDLER_AON_GEN_DWC3_RESET_N);
	set32(priv->pipehandler + PIPEHANDLER_AON_GEN,
	      PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
}

static void atcphy_dwc3_reset_deassert(struct apple_atcphy_priv *priv)
{
	clear32(priv->pipehandler + PIPEHANDLER_AON_GEN,
		PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
	set32(priv->pipehandler + PIPEHANDLER_AON_GEN,
	      PIPEHANDLER_AON_GEN_DWC3_RESET_N);
}

static void atcphy_usb2_power_off(struct apple_atcphy_priv *priv)
{
	mask32(priv->usb2phy + USB2PHY_USBCTL, USB2PHY_USBCTL_USB_MODE,
	       USB2PHY_USBCTL_ISOLATION);
	udelay(10);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_SIDDQ);
	udelay(10);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
	udelay(10);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_RESET);
	udelay(10);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_APB_RESET_N);
	udelay(10);
	set32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_APBCLK_GATE_OFF);
	set32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_REFCLK_GATE_OFF);
}

static int atcphy_usb2_power_on(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);
	int ret;

	set32(priv->usb2phy + USB2PHY_SIG,
	      USB2PHY_SIG_VBUSDET_FORCE_VAL | USB2PHY_SIG_VBUSDET_FORCE_EN |
	      USB2PHY_SIG_VBUSVLDEXT_FORCE_VAL | USB2PHY_SIG_VBUSVLDEXT_FORCE_EN);
	udelay(10);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_SIDDQ);
	udelay(10);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_RESET);
	udelay(10);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
	udelay(10);
	if (priv->usb2phy_reg) {
		set32(priv->core + ATCPHY_EVT_USB2_CTL,
		      ATCPHY_EVT_USB2_CTL_LOAD_CNT | ATCPHY_EVT_USB2_CTL_EVT_EN);
		udelay(10);
	}
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_APB_RESET_N);
	udelay(10);
	clear32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_APBCLK_GATE_OFF);
	clear32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_REFCLK_GATE_OFF);

	if (priv->usb2phy_reg)
		mdelay(ATCPHY_T8140_EUSB2_SETTLE_MS);

	writel(USB2PHY_USBCTL_RUN, priv->usb2phy + USB2PHY_USBCTL);

	if (!priv->usb2phy_reg)
		return 0;

	/* Per-device eUSB2 defaults; the resets above cleared them. */
	ret = atcphy_apply_tunable(dev, priv->usb2phy_reg,
				   priv->usb2phy_reg_size,
				   "apple,tunable-usb2phy-reg-dflt");
	if (ret)
		dev_err(dev, "failed to apply required eUSB2 defaults (%d)\n", ret);

	return ret;
}

static int atcphy_power_off(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);
	u32 reg;
	int ret;

	clear32(priv->core + ATCPHY_POWER_CTRL, ATCPHY_POWER_PHY_RESET_N);
	set32(priv->core + ATCPHY_POWER_CTRL, ATCPHY_POWER_CLAMP_EN);
	clear32(priv->core + ATCPHY_MISC, ATCPHY_MISC_RESET_N | ATCPHY_MISC_LANE_SWAP);
	clear32(priv->core + ATCPHY_POWER_CTRL, ATCPHY_POWER_APB_RESET_N);

	clear32(priv->core + ATCPHY_POWER_CTRL, ATCPHY_POWER_SLEEP_BIG);
	ret = readl_poll_timeout(priv->core + ATCPHY_POWER_STAT, reg,
				 !(reg & ATCPHY_POWER_SLEEP_BIG), 1000);
	if (ret) {
		dev_err(dev, "failed to put the PHY to sleep (big)\n");
		return ret;
	}

	clear32(priv->core + ATCPHY_POWER_CTRL, ATCPHY_POWER_SLEEP_SMALL);
	ret = readl_poll_timeout(priv->core + ATCPHY_POWER_STAT, reg,
				 !(reg & ATCPHY_POWER_SLEEP_SMALL), 1000);
	if (ret) {
		dev_err(dev, "failed to put the PHY to sleep (small)\n");
		return ret;
	}

	priv->powered = false;
	return 0;
}

static int atcphy_stop(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);

	/* The fast restart path is unsafe as soon as teardown begins. */
	priv->configured = false;
	atcphy_dwc3_reset_assert(priv);
	atcphy_usb2_power_off(priv);
	mask32(priv->pipehandler + PIPEHANDLER_MUX_CTRL,
	       PIPEHANDLER_MUX_CTRL_CLK,
	       FIELD_PREP(PIPEHANDLER_MUX_CTRL_CLK, PIPEHANDLER_MUX_CTRL_CLK_OFF));
	clear32(priv->pipehandler + PIPEHANDLER_NONSELECTED_OVERRIDE,
		PIPEHANDLER_DUMMY_PHY_EN);

	return atcphy_power_off(dev);
}

static int atcphy_startup_failed(struct udevice *dev, int ret)
{
	int cleanup_ret = atcphy_stop(dev);

	if (cleanup_ret)
		dev_err(dev, "failed to unwind PHY startup (%d)\n", cleanup_ret);

	return ret;
}

static void atcphy_setup_pipehandler_dummy(struct apple_atcphy_priv *priv)
{
	void __iomem *mux = priv->pipehandler + PIPEHANDLER_MUX_CTRL;

	mask32(mux, PIPEHANDLER_MUX_CTRL_CLK,
	       FIELD_PREP(PIPEHANDLER_MUX_CTRL_CLK, PIPEHANDLER_MUX_CTRL_CLK_OFF));
	udelay(10);
	mask32(mux, PIPEHANDLER_MUX_CTRL_DATA,
	       FIELD_PREP(PIPEHANDLER_MUX_CTRL_DATA,
			  PIPEHANDLER_MUX_CTRL_DATA_DUMMY));
	udelay(10);
	mask32(mux, PIPEHANDLER_MUX_CTRL_CLK,
	       FIELD_PREP(PIPEHANDLER_MUX_CTRL_CLK,
			  PIPEHANDLER_MUX_CTRL_CLK_DUMMY));
	udelay(10);

	/* The dwc3 core does not finish initialising without the dummy PHY. */
	set32(priv->pipehandler + PIPEHANDLER_NONSELECTED_OVERRIDE,
	      PIPEHANDLER_DUMMY_PHY_EN);
}

/* Bring the block up in USB2 mode: SuperSpeed lanes off, PIPE on the dummy PHY. */
static int atcphy_configure_usb2(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);
	void __iomem *core = priv->core;
	u32 reg;
	int ret;

	/* Stay conservative if startup and the subsequent power-off both fail. */
	priv->powered = true;
	priv->configured = false;
	atcphy_setup_pipehandler_dummy(priv);
	ret = atcphy_usb2_power_on(dev);
	if (ret)
		goto err_power_off;

	set32(core + ATCPHY_MISC, ATCPHY_MISC_RESET_N);

	set32(core + ATCPHY_POWER_CTRL, ATCPHY_POWER_SLEEP_SMALL);
	ret = readl_poll_timeout(core + ATCPHY_POWER_STAT, reg,
				 reg & ATCPHY_POWER_SLEEP_SMALL, 100000);
	if (ret) {
		dev_err(dev, "failed to wake the PHY (small)\n");
		goto err_power_off;
	}

	set32(core + ATCPHY_POWER_CTRL, ATCPHY_POWER_SLEEP_BIG);
	ret = readl_poll_timeout(core + ATCPHY_POWER_STAT, reg,
				 reg & ATCPHY_POWER_SLEEP_BIG, 100000);
	if (ret) {
		dev_err(dev, "failed to wake the PHY (big)\n");
		goto err_power_off;
	}

	clear32(core + ATCPHY_POWER_CTRL, ATCPHY_POWER_CLAMP_EN);
	set32(core + ATCPHY_POWER_CTRL, ATCPHY_POWER_APB_RESET_N);

	/* The SuperSpeed tunables are left for the OS in USB2-only mode. */

	set32(core + ACIOPHY_CFG0, ACIOPHY_CFG0_COMMON_SMALL);
	udelay(10);
	set32(core + ACIOPHY_CFG0, ACIOPHY_CFG0_COMMON_SMALL_OV);
	udelay(10);
	set32(core + ACIOPHY_CFG0, ACIOPHY_CFG0_COMMON_BIG);
	udelay(10);
	set32(core + ACIOPHY_CFG0, ACIOPHY_CFG0_COMMON_BIG_OV);
	udelay(10);
	clear32(core + ACIOPHY_CFG0, ACIOPHY_CFG0_COMMON_CLAMP);
	udelay(10);
	set32(core + ACIOPHY_CFG0, ACIOPHY_CFG0_COMMON_CLAMP_OV);
	udelay(10);
	set32(core + AUS_COMMON_SHIM_BLK_BIAS_REG,
	      AUS_COMMON_SHIM_BLK_BIAS_REG_BGBIAS_OV);
	udelay(10);

	/* Both lanes off, USB3 crossbar, no lane swap, no DP */
	mask32(core + ACIOPHY_LANE_MODE_T8122,
	       ACIOPHY_LANE_MODE_RX0 | ACIOPHY_LANE_MODE_TX0 |
	       ACIOPHY_LANE_MODE_RX1 | ACIOPHY_LANE_MODE_TX1,
	       FIELD_PREP(ACIOPHY_LANE_MODE_RX0, ACIOPHY_LANE_MODE_OFF) |
	       FIELD_PREP(ACIOPHY_LANE_MODE_TX0, ACIOPHY_LANE_MODE_OFF) |
	       FIELD_PREP(ACIOPHY_LANE_MODE_RX1, ACIOPHY_LANE_MODE_OFF) |
	       FIELD_PREP(ACIOPHY_LANE_MODE_TX1, ACIOPHY_LANE_MODE_OFF));
	mask32(core + ACIOPHY_CROSSBAR_T8122, ACIOPHY_CROSSBAR_PROTOCOL,
	       FIELD_PREP(ACIOPHY_CROSSBAR_PROTOCOL,
			  ACIOPHY_CROSSBAR_PROTOCOL_USB3));
	clear32(core + ATCPHY_MISC, ATCPHY_MISC_LANE_SWAP);
	clear32(core + ACIOPHY_CROSSBAR_T8122,
		ACIOPHY_CROSSBAR_DP_SINGLE_PMA | ACIOPHY_CROSSBAR_DP_BOTH_PMA);

	set32(core + ATCPHY_POWER_CTRL, ATCPHY_POWER_PHY_RESET_N);
	ret = readl_poll_timeout(core + AUS_COMMON_DIG_RCAL1, reg,
				 reg & AUS_COMMON_DIG_RCAL1_ALL_CODES_DONE,
				 100000);
	if (ret) {
		dev_err(dev, "resistor calibration did not finish\n");
		goto err_power_off;
	}

	priv->configured = true;
	return 0;

err_power_off:
	return atcphy_startup_failed(dev, ret);
}

static int apple_atcphy_usb2_init(struct phy *phy)
{
	struct udevice *rdev = dev_get_parent(phy->dev);
	struct apple_atcphy_priv *priv = dev_get_priv(rdev);
	int ret;

	if (!priv->usb2_only || phy->id != PHY_TYPE_USB2)
		return 0;

	/* dwc3 releasing its reset powered the USB2 PHY off; bring it back. */
	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST);
	if (!priv->configured) {
		/* Finish an earlier incomplete shutdown before reconfiguration. */
		if (priv->powered) {
			ret = atcphy_stop(rdev);
			if (ret)
				return ret;
		}

		return atcphy_configure_usb2(rdev);
	}

	ret = atcphy_usb2_power_on(rdev);
	if (ret)
		return atcphy_startup_failed(rdev, ret);

	return 0;
}

static int apple_atcphy_of_xlate(struct phy *phy,
				 struct ofnode_phandle_args *args)
{
	if (args->args_count != 1)
		return -EINVAL;

	phy->id = args->args[0];
	return 0;
}

/*
 * T8152 Type-C ports: synchronize the eUSB2 PHY with the port's repeater
 * again, as Linux does after every attach (atcphy_t8152_usb2_reset() in
 * drivers/phy/apple/atc.c, whose sequence this is). The port controller
 * resets the repeater when a partner attaches, and the PHY then reports no
 * partner until it has been through its power-up once more. The rest of the
 * PHY is left as the firmware before U-Boot set it up.
 */
static int apple_atcphy_t8152_usb2_reset(struct phy *phy)
{
	struct udevice *rdev = dev_get_parent(phy->dev);
	struct apple_atcphy_priv *priv = dev_get_priv(rdev);
	const u32 sig_host = USB2PHY_SIG_HOST | USB2PHY_SIG_VBUSDET_FORCE_VAL |
			     USB2PHY_SIG_VBUSDET_FORCE_EN;

	if (!device_is_compatible(rdev, "apple,t8152-atcphy"))
		return 0;
	if (!priv->usb2phy || !priv->usb2evt)
		return -ENOENT;

	atcphy_usb2_power_off(priv);

	mask32(priv->usb2phy + USB2PHY_SIG, sig_host,
	       USB2PHY_SIG_VBUSDET_FORCE_VAL | USB2PHY_SIG_VBUSDET_FORCE_EN);
	mask32(priv->usb2phy + USB2PHY_CFG0, 0x3, 0x1);
	mask32(priv->usb2phy + USB2PHY_CFG1, 0x7f000000, 0x23000000);
	mask32(priv->usb2phy + USB2PHY_CFG2, 0x703, 0x103);
	mask32(priv->usb2phy + USB2PHY_SIG, sig_host, sig_host);
	mdelay(10);

	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_SIDDQ);
	mdelay(1);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_RESET);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
	set32(priv->usb2evt + USB2EVT_CTL,
	      USB2EVT_CTL_LOAD_CNT | USB2EVT_CTL_EVT_EN);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_APB_RESET_N);
	clear32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_APBCLK_GATE_OFF);
	clear32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_REFCLK_GATE_OFF);
	mdelay(1);
	if (!readl(priv->usb2evt + USB2EVT_UTMI_CNT))
		dev_warn(rdev, "eUSB2 PHY reset: no UTMI clock events\n");
	mdelay(5);
	mask32(priv->usb2phy + USB2PHY_USBCTL, USB2PHY_USBCTL_USB_MODE,
	       USB2PHY_USBCTL_RUN);

	return 0;
}

static const struct phy_ops apple_atcphy_ops = {
	.of_xlate = apple_atcphy_of_xlate,
	.init = apple_atcphy_usb2_init,
	.reset = apple_atcphy_t8152_usb2_reset,
};

static struct driver apple_atcphy_driver = {
	.name = "apple-atcphy",
	.id = UCLASS_PHY,
	.ops = &apple_atcphy_ops,
};

static int apple_atcphy_reset_of_xlate(struct reset_ctl *reset_ctl,
				       struct ofnode_phandle_args *args)
{
	if (args->args_count != 0)
		return -EINVAL;

	return 0;
}

static int apple_atcphy_rst_assert(struct reset_ctl *reset_ctl)
{
	struct apple_atcphy_priv *priv = dev_get_priv(reset_ctl->dev);

	if (!priv->usb2_only && !priv->direct_usb2)
		return 0;

	atcphy_dwc3_reset_assert(priv);
	atcphy_usb2_power_off(priv);

	return 0;
}

static int apple_atcphy_rst_deassert(struct reset_ctl *reset_ctl)
{
	struct apple_atcphy_priv *priv = dev_get_priv(reset_ctl->dev);
	int ret;

	if (priv->usb2_only) {
		atcphy_dwc3_reset_deassert(priv);
		return 0;
	}

	if (!priv->direct_usb2)
		return 0;

	/*
	 * Stage 2 (aura/m1n1) brings up USB2PHY without USB2PHY_SIG_HOST
	 * (device mode) and leaves the PHY running. Stop DWC3 and isolate
	 * USB2 without touching SuperSpeed common power or DP lane routing,
	 * latch USB2PHY_SIG_HOST while stopped, restart USB2, and release
	 * DWC3.
	 */
	atcphy_dwc3_reset_assert(priv);
	atcphy_usb2_power_off(priv);
	atcphy_setup_pipehandler_dummy(priv);
	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST);
	ret = atcphy_usb2_power_on(reset_ctl->dev);
	if (ret)
		return ret;
	atcphy_dwc3_reset_deassert(priv);

	return 0;
}

static const struct reset_ops apple_atcphy_reset_ops = {
	.of_xlate = apple_atcphy_reset_of_xlate,
	.rst_assert = apple_atcphy_rst_assert,
	.rst_deassert = apple_atcphy_rst_deassert,
};

/*
 * The A18 Pro's USB-C port reaches dwc3 only as USB2, through a hub on the
 * board; nothing else brings this PHY up before U-Boot runs.  Reset whatever
 * the boot firmware left, then establish USB2 host mode while dwc3 is still
 * held in reset.  SuperSpeed, DisplayPort and the Type-C controller are left
 * to the OS.
 */
static int apple_atcphy_t8140_probe(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);
	int ret;

	priv->core = dev_read_addr_name_ptr(dev, "core");
	priv->pipehandler = dev_read_addr_name_ptr(dev, "pipehandler");
	priv->usb2phy = dev_read_addr_name_ptr(dev, "usb2phy");
	priv->usb2phy_reg = dev_read_addr_size_name_ptr(dev, "usb2phy-reg",
							&priv->usb2phy_reg_size);
	if (!priv->core || !priv->pipehandler || !priv->usb2phy ||
	    !priv->usb2phy_reg || priv->usb2phy_reg_size < sizeof(u32))
		return -EINVAL;

	priv->powered = true;
	ret = atcphy_stop(dev);
	if (ret)
		return ret;

	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST);
	ret = atcphy_configure_usb2(dev);
	if (ret)
		return ret;

	priv->usb2_only = true;
	return 0;
}

static int apple_atcphy_reset_bind(struct udevice *dev)
{
	struct udevice *child;

	return device_bind(dev, &apple_atcphy_driver, "apple-atcphy", NULL,
			   dev_ofnode(dev), &child);
}

static int apple_atcphy_reset_probe(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);
	fdt_size_t pipe_size, usb2_size;

	if (device_is_compatible(dev, "apple,t8140-atcphy"))
		return apple_atcphy_t8140_probe(dev);

	/* For apple_atcphy_t8152_usb2_reset(); nothing is touched until then. */
	if (device_is_compatible(dev, "apple,t8152-atcphy")) {
		priv->usb2phy = dev_read_addr_name_ptr(dev, "usb2phy");
		priv->usb2evt = dev_read_addr_name_ptr(dev, "usb2evt");
		return 0;
	}

	/*
	 * Direct Type-C ports on T8103-generation PHYs (T8103/T8112/T6000/T6020):
	 * map only the USB2 and pipehandler banks; leave hardware untouched
	 * until xhci-dwc3 requests a host start via reset_deassert().
	 * T8122-generation PHYs need ATCPHY_EVT_USB2_CTL in core and are left
	 * out of this path.
	 */
	if (!device_is_compatible(dev, "apple,t8103-atcphy") &&
	    !device_is_compatible(dev, "apple,t6000-atcphy"))
		return 0;

	priv->pipehandler = dev_read_addr_size_name_ptr(dev, "pipehandler",
							&pipe_size);
	priv->usb2phy = dev_read_addr_size_name_ptr(dev, "usb2phy",
						    &usb2_size);
	if (priv->pipehandler &&
	    IS_ALIGNED((uintptr_t)priv->pipehandler, sizeof(u32)) &&
	    pipe_size >= PIPEHANDLER_NONSELECTED_OVERRIDE + sizeof(u32) &&
	    priv->usb2phy &&
	    IS_ALIGNED((uintptr_t)priv->usb2phy, sizeof(u32)) &&
	    usb2_size >= USB2PHY_MISCTUNE + sizeof(u32))
		priv->direct_usb2 = true;

	return 0;
}

static int apple_atcphy_reset_remove(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);

	/* Leave dwc3 in reset and the PHY off for the OS driver. */
	if (priv->usb2_only)
		return atcphy_stop(dev);

	return 0;
}

static const struct udevice_id apple_atcphy_ids[] = {
	{ .compatible = "apple,t6000-atcphy" },
	{ .compatible = "apple,t8103-atcphy" },
	{ .compatible = "apple,t8122-atcphy" },
	{ .compatible = "apple,t8140-atcphy" },
	{ .compatible = "apple,t8152-atcphy" },
	{ }
};

U_BOOT_DRIVER(apple_atcphy_reset) = {
	.name = "apple-atcphy-reset",
	.id = UCLASS_RESET,
	.of_match = apple_atcphy_ids,
	.ops = &apple_atcphy_reset_ops,
	.bind = apple_atcphy_reset_bind,
	.probe = apple_atcphy_reset_probe,
	.remove = apple_atcphy_reset_remove,
	.priv_auto = sizeof(struct apple_atcphy_priv),
	.flags = DM_FLAG_OS_PREPARE | DM_FLAG_VITAL,
};

/*
 * M4 Pro and M4 Max (T6040, T6041). The USB2 registers are those of the older
 * PHYs, but the host role is not: SIG[14:12] and the forced VBUSVLDEXT stay
 * clear, where T8132 sets SIG[6:4]. The event block is a bank of its own.
 * The sequences follow Linux's drivers/phy/apple/t6040-usb2.c.
 *
 * Every field is read back before DWC3 leaves its reset, so that nothing
 * touches a controller that may not be there: the port then stays unused.
 */
static int atcphy_t6040_stop(struct apple_atcphy_priv *priv)
{
	const u32 aon_mask = PIPEHANDLER_AON_GEN_DWC3_RESET_N |
			     PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN;
	const u32 ctl_mask = USB2PHY_CTL_PORT_RESET | USB2PHY_CTL_SIDDQ |
			     USB2PHY_CTL_RESET;
	const u32 gates = USB2PHY_MISCTUNE_APBCLK_GATE_OFF |
			  USB2PHY_MISCTUNE_REFCLK_GATE_OFF;
	u32 aon, ctl, mode, tune;

	atcphy_dwc3_reset_assert(priv);

	ctl = readl(priv->usb2phy + USB2PHY_CTL);
	if (ctl == ~0U)
		return -EIO;
	if (!(ctl & USB2PHY_CTL_PORT_RESET)) {
		set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
		mdelay(5);
	}
	mask32(priv->usb2phy + USB2PHY_USBCTL, USB2PHY_USBCTL_USB_MODE,
	       USB2PHY_USBCTL_ISOLATION);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_SIDDQ);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_RESET);
	set32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_APBCLK_GATE_OFF);
	set32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_REFCLK_GATE_OFF);
	udelay(1);

	aon = readl(priv->pipehandler + PIPEHANDLER_AON_GEN);
	ctl = readl(priv->usb2phy + USB2PHY_CTL);
	mode = readl(priv->usb2phy + USB2PHY_USBCTL);
	tune = readl(priv->usb2phy + USB2PHY_MISCTUNE);
	if (aon == ~0U || ctl == ~0U || mode == ~0U || tune == ~0U ||
	    (aon & aon_mask) != PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN ||
	    (ctl & ctl_mask) != ctl_mask ||
	    (mode & USB2PHY_USBCTL_USB_MODE) != USB2PHY_USBCTL_ISOLATION ||
	    (tune & gates) != gates)
		return -EIO;

	return 0;
}

static bool atcphy_t6040_usb2_runs(struct apple_atcphy_priv *priv)
{
	const u32 ctl_mask = USB2PHY_CTL_RESET | USB2PHY_CTL_PORT_RESET |
			     USB2PHY_CTL_APB_RESET_N | USB2PHY_CTL_SIDDQ;
	const u32 sig_mask = USB2PHY_SIG_HOST | USB2PHY_SIG_VBUSDET_FORCE_VAL |
			     USB2PHY_SIG_VBUSDET_FORCE_EN |
			     USB2PHY_SIG_VBUSVLDEXT_FORCE_VAL |
			     USB2PHY_SIG_VBUSVLDEXT_FORCE_EN;
	const u32 gates = USB2PHY_MISCTUNE_APBCLK_GATE_OFF |
			  USB2PHY_MISCTUNE_REFCLK_GATE_OFF;
	u32 ctl = readl(priv->usb2phy + USB2PHY_CTL);
	u32 sig = readl(priv->usb2phy + USB2PHY_SIG);
	u32 tune = readl(priv->usb2phy + USB2PHY_MISCTUNE);
	u32 mode = readl(priv->usb2phy + USB2PHY_USBCTL);
	u32 evt = readl(priv->usb2evt + USB2EVT_CTL);

	if (ctl == ~0U || sig == ~0U || tune == ~0U || mode == ~0U || evt == ~0U)
		return false;

	return (ctl & ctl_mask) == USB2PHY_CTL_APB_RESET_N &&
	       (sig & sig_mask) ==
	       (USB2PHY_SIG_VBUSDET_FORCE_VAL | USB2PHY_SIG_VBUSDET_FORCE_EN) &&
	       !(tune & gates) &&
	       (mode & USB2PHY_USBCTL_USB_MODE) == USB2PHY_USBCTL_RUN &&
	       (evt & USB2EVT_CTL_EVT_EN);
}

static int atcphy_t6040_start(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);
	const u32 aon_mask = PIPEHANDLER_AON_GEN_DWC3_RESET_N |
			     PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN;
	u32 aon, status;
	int ret;

	atcphy_setup_pipehandler_dummy(priv);

	/*
	 * Keep the five signal mutations separate, matching Linux's
	 * t6040_usb2_on_locked() before applying the USB2 tunables.
	 */
	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST_2);
	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST_1);
	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST_0);
	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_VBUSDET_FORCE_VAL);
	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_VBUSDET_FORCE_EN);

	ret = atcphy_apply_tunable(dev, priv->usb2phy, priv->usb2phy_size,
				   "apple,tunable-usb2-default");
	if (ret && ret != -ENOENT) {
		dev_err(dev, "invalid apple,tunable-usb2-default (%d)\n", ret);
		return ret;
	}
	ret = atcphy_apply_tunable(dev, priv->usb2phy, priv->usb2phy_size,
				   "apple,tunable-usb2-host");
	if (ret == -ENOENT) {
		clear32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST);
	} else if (ret) {
		dev_err(dev, "invalid apple,tunable-usb2-host (%d)\n", ret);
		return ret;
	}
	/* Forced VBUS valid belongs only to the device role. */
	clear32(priv->usb2phy + USB2PHY_SIG,
		USB2PHY_SIG_VBUSVLDEXT_FORCE_VAL |
		USB2PHY_SIG_VBUSVLDEXT_FORCE_EN);
	mdelay(10);

	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_SIDDQ);
	udelay(10);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_RESET);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
	set32(priv->usb2evt + USB2EVT_CTL,
	      USB2EVT_CTL_LOAD_CNT | USB2EVT_CTL_EVT_EN);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_APB_RESET_N);
	clear32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_APBCLK_GATE_OFF);
	clear32(priv->usb2phy + USB2PHY_MISCTUNE, USB2PHY_MISCTUNE_REFCLK_GATE_OFF);

	udelay(30);
	status = readl(priv->usb2evt + USB2EVT_UTMI_CNT);
	if (status == ~0U) {
		dev_err(dev, "USB2 event bank did not answer, port left unused\n");
		return -EIO;
	}

	mdelay(5);
	mask32(priv->usb2phy + USB2PHY_USBCTL, USB2PHY_USBCTL_USB_MODE,
	       USB2PHY_USBCTL_RUN);

	if (!atcphy_t6040_usb2_runs(priv)) {
		dev_err(dev, "USB2 PHY did not start, port left unused\n");
		return -EIO;
	}

	atcphy_dwc3_reset_deassert(priv);
	aon = readl(priv->pipehandler + PIPEHANDLER_AON_GEN);
	if (aon == ~0U ||
	    (aon & aon_mask) != PIPEHANDLER_AON_GEN_DWC3_RESET_N) {
		dev_err(dev, "DWC3 did not leave reset, port left unused\n");
		return -EIO;
	}

	return 0;
}

/*
 * On direct Type-C ports the USB2 and PIPE banks are independent of
 * SuperSpeed common power. Keep the common block and lane routing intact.
 * See Linux drivers/phy/apple/atc.c, atcphy_setup_pipehandler() and
 * atcphy_usb2_set_mode(). The host role is sampled while USB2 is stopped.
 */
static int apple_usb2_assert(struct reset_ctl *rst)
{
	struct apple_atcphy_priv *priv = dev_get_priv(rst->dev);

	if (priv->usb2evt)
		return atcphy_t6040_stop(priv);

	atcphy_dwc3_reset_assert(priv);
	atcphy_usb2_power_off(priv);

	return 0;
}

static int apple_usb2_deassert(struct reset_ctl *rst)
{
	struct apple_atcphy_priv *priv = dev_get_priv(rst->dev);
	int ret;

	if (priv->usb2evt)
		return atcphy_t6040_start(rst->dev);

	set32(priv->pipehandler + PIPEHANDLER_USB2_CONFIG,
	      PIPEHANDLER_USB2_CONFIG_EN);
	atcphy_setup_pipehandler_dummy(priv);
	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST_T8132);
	ret = atcphy_usb2_power_on(rst->dev);
	if (ret)
		return ret;

	atcphy_dwc3_reset_deassert(priv);

	return 0;
}

static const struct reset_ops apple_usb2_reset_ops = {
	.of_xlate = apple_atcphy_reset_of_xlate,
	.rst_assert = apple_usb2_assert,
	.rst_deassert = apple_usb2_deassert,
};

static int apple_usb2_bind(struct udevice *dev)
{
	/*
	 * The M3 Ultra's PHY also carries the T6040 compatible, but its
	 * controllers use another driver. Leave those ports as they are.
	 */
	if (device_is_compatible(dev, "apple,t6032-atcphy"))
		return -ENODEV;

	return 0;
}

static int apple_usb2_probe(struct udevice *dev)
{
	struct apple_atcphy_priv *priv = dev_get_priv(dev);
	bool t6040 = device_is_compatible(dev, "apple,t6040-atcphy");
	struct udevice *child;
	fdt_size_t size;

	priv->pipehandler = dev_read_addr_size_name_ptr(dev, "pipehandler", &size);
	if (!priv->pipehandler || !IS_ALIGNED((uintptr_t)priv->pipehandler, sizeof(u32)) ||
	    size < PIPEHANDLER_USB2_CONFIG + sizeof(u32))
		return -EINVAL;

	priv->usb2phy = dev_read_addr_size_name_ptr(dev, t6040 ? "bank0" : "usb2phy",
						    &size);
	if (!priv->usb2phy || !IS_ALIGNED((uintptr_t)priv->usb2phy, sizeof(u32)) ||
	    size < USB2PHY_MISCTUNE + sizeof(u32))
		return -EINVAL;

	if (t6040) {
		priv->usb2phy_size = size;
		priv->usb2evt = dev_read_addr_size_name_ptr(dev, "bank1", &size);
		if (!priv->usb2evt || !IS_ALIGNED((uintptr_t)priv->usb2evt, sizeof(u32)) ||
		    size < USB2EVT_UTMI_CNT + sizeof(u32))
			return -EINVAL;
	}

	return device_bind(dev, &apple_atcphy_driver, "apple-atcphy", NULL,
			   dev_ofnode(dev), &child);
}

static const struct udevice_id apple_usb2_phy_ids[] = {
	{ .compatible = "apple,t8132-atcphy" },
	{ .compatible = "apple,t6040-atcphy" },
	{ }
};

U_BOOT_DRIVER(apple_usb2_reset) = {
	.name = "apple-usb2-reset",
	.id = UCLASS_RESET,
	.of_match = apple_usb2_phy_ids,
	.ops = &apple_usb2_reset_ops,
	.bind = apple_usb2_bind,
	.probe = apple_usb2_probe,
	.priv_auto = sizeof(struct apple_atcphy_priv),
	/* The host still needs its PHY and reset during the first remove pass. */
	.flags = DM_FLAG_OS_PREPARE | DM_FLAG_VITAL,
};

/*
 * T6050 combo PHY (apple,t6050-combo-phy): USB2 host mode only in U-Boot.
 * SuperSpeed lanes, USB4/CIO, DisplayPort, and the PHY wrapper/firmware stay
 * powered off for the OS.
 */
#define PIPEHANDLER_MUX_CTRL_T6050_CLK		GENMASK(6, 4)
#define PIPEHANDLER_MUX_CTRL_T6050_DATA		GENMASK(1, 0)
#define PIPEHANDLER_MUX_CTRL_T6050_MASK		(PIPEHANDLER_MUX_CTRL_T6050_CLK | \
						 PIPEHANDLER_MUX_CTRL_T6050_DATA)
#define PIPEHANDLER_MUX_CTRL_T6050_DUMMY	(FIELD_PREP(PIPEHANDLER_MUX_CTRL_T6050_CLK, 4) | \
						 PIPEHANDLER_MUX_CTRL_DATA_DUMMY)

struct apple_t6050_combo_priv {
	void __iomem *usb2phy;
	fdt_size_t usb2phy_size;
	void __iomem *usb2_digital;
	void __iomem *pipehandler;
	struct power_domain pd_aon;
	struct power_domain pd_common;
	struct power_domain pd_usb;
	bool pd_aon_ok;
	bool pd_common_ok;
	bool pd_usb_ok;
	bool usb2_active;
};

static void apple_t6050_combo_usb2_stop(struct apple_t6050_combo_priv *priv)
{
	if (!priv->usb2_active)
		return;

	if (!(readl(priv->usb2phy + USB2PHY_CTL) & USB2PHY_CTL_PORT_RESET)) {
		set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
		udelay(5000);
	}
	mask32(priv->usb2phy + USB2PHY_USBCTL, USB2PHY_USBCTL_USB_MODE,
	       USB2PHY_USBCTL_ISOLATION);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_SIDDQ);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_RESET);
	set32(priv->usb2phy + USB2PHY_MISCTUNE,
	      USB2PHY_MISCTUNE_APBCLK_GATE_OFF |
	      USB2PHY_MISCTUNE_REFCLK_GATE_OFF);
	udelay(1);
	priv->usb2_active = false;
}

static int apple_t6050_combo_pipe_cold_dummy(struct apple_t6050_combo_priv *priv)
{
	void __iomem *mux_reg = priv->pipehandler + PIPEHANDLER_MUX_CTRL;
	u32 mux;

	if (readl(priv->pipehandler + PIPEHANDLER_AON_GEN) &
	    PIPEHANDLER_AON_GEN_DWC3_RESET_N)
		return -EBUSY;

	mux = readl(mux_reg) & PIPEHANDLER_MUX_CTRL_T6050_MASK;
	/* Only park an uninitialized or already-dummy PIPE; leave live producers alone. */
	if (mux != 0 && (mux & PIPEHANDLER_MUX_CTRL_T6050_DATA) !=
			PIPEHANDLER_MUX_CTRL_DATA_DUMMY)
		return -EBUSY;

	if (mux != PIPEHANDLER_MUX_CTRL_T6050_DUMMY) {
		mask32(mux_reg, PIPEHANDLER_MUX_CTRL_T6050_CLK, 0);
		udelay(10);
		mask32(mux_reg, PIPEHANDLER_MUX_CTRL_T6050_DATA,
		       PIPEHANDLER_MUX_CTRL_DATA_DUMMY);
		udelay(10);
		mask32(mux_reg, PIPEHANDLER_MUX_CTRL_T6050_CLK,
		       FIELD_PREP(PIPEHANDLER_MUX_CTRL_T6050_CLK, 4));
		udelay(10);
		if ((readl(mux_reg) & PIPEHANDLER_MUX_CTRL_T6050_MASK) !=
		    PIPEHANDLER_MUX_CTRL_T6050_DUMMY)
			return -EIO;
	}

	return 0;
}

static int apple_t6050_combo_usb2_start(struct udevice *dev)
{
	struct apple_t6050_combo_priv *priv = dev_get_priv(dev);
	int ret;

	ret = atcphy_apply_tunable(dev, priv->usb2phy, priv->usb2phy_size,
				   "apple,tunable-usb2-default");
	if (ret && ret != -ENOENT)
		return ret;

	ret = atcphy_apply_tunable(dev, priv->usb2phy, priv->usb2phy_size,
				   "apple,tunable-usb2-host");
	if (ret && ret != -ENOENT)
		return ret;

	set32(priv->usb2phy + USB2PHY_SIG, USB2PHY_SIG_HOST);
	udelay(10000);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_SIDDQ);
	udelay(10);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_RESET);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
	set32(priv->usb2_digital + USB2EVT_CTL,
	      USB2EVT_CTL_LOAD_CNT | USB2EVT_CTL_EVT_EN);
	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_APB_RESET_N);
	clear32(priv->usb2phy + USB2PHY_MISCTUNE,
		USB2PHY_MISCTUNE_APBCLK_GATE_OFF |
		USB2PHY_MISCTUNE_REFCLK_GATE_OFF);
	udelay(5030);
	mask32(priv->usb2phy + USB2PHY_USBCTL, USB2PHY_USBCTL_USB_MODE,
	       USB2PHY_USBCTL_RUN);
	priv->usb2_active = true;

	return 0;
}

static int apple_t6050_combo_usb2_reset(struct phy *phy)
{
	struct udevice *rdev = dev_get_parent(phy->dev);
	struct apple_t6050_combo_priv *priv = dev_get_priv(rdev);

	if (phy->id != PHY_TYPE_USB2 || !priv->usb2_active)
		return 0;

	set32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
	if (!(readl(priv->usb2phy + USB2PHY_CTL) & USB2PHY_CTL_PORT_RESET))
		return -EIO;
	udelay(5000);
	clear32(priv->usb2phy + USB2PHY_CTL, USB2PHY_CTL_PORT_RESET);
	if (readl(priv->usb2phy + USB2PHY_CTL) & USB2PHY_CTL_PORT_RESET)
		return -EIO;

	return 0;
}

static const struct phy_ops apple_t6050_combo_phy_ops = {
	.of_xlate = apple_atcphy_of_xlate,
	.reset = apple_t6050_combo_usb2_reset,
};

static struct driver apple_t6050_combo_phy_driver = {
	.name = "apple-t6050-combo-phy",
	.id = UCLASS_PHY,
	.ops = &apple_t6050_combo_phy_ops,
};

static int apple_t6050_combo_reset_of_xlate(struct reset_ctl *reset_ctl,
					    struct ofnode_phandle_args *args)
{
	if (args->args_count != 1 || args->args[0] != 0)
		return -EINVAL;

	reset_ctl->id = args->args[0];
	return 0;
}

static int apple_t6050_combo_assert(struct reset_ctl *rst)
{
	struct apple_t6050_combo_priv *priv = dev_get_priv(rst->dev);

	clear32(priv->pipehandler + PIPEHANDLER_AON_GEN,
		PIPEHANDLER_AON_GEN_DWC3_RESET_N);
	set32(priv->pipehandler + PIPEHANDLER_AON_GEN,
	      PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
	apple_t6050_combo_usb2_stop(priv);

	return 0;
}

static int apple_t6050_combo_deassert(struct reset_ctl *rst)
{
	struct apple_t6050_combo_priv *priv = dev_get_priv(rst->dev);
	int ret;

	clear32(priv->pipehandler + PIPEHANDLER_AON_GEN,
		PIPEHANDLER_AON_GEN_DWC3_RESET_N);
	set32(priv->pipehandler + PIPEHANDLER_AON_GEN,
	      PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);

	ret = apple_t6050_combo_pipe_cold_dummy(priv);
	if (ret) {
		dev_err(rst->dev, "failed to park T6050 PIPE on dummy (%d)\n", ret);
		return ret;
	}

	ret = apple_t6050_combo_usb2_start(rst->dev);
	if (ret) {
		dev_err(rst->dev, "failed to start T6050 USB2 PHY (%d)\n", ret);
		return ret;
	}

	set32(priv->pipehandler + PIPEHANDLER_NONSELECTED_OVERRIDE,
	      PIPEHANDLER_DUMMY_PHY_EN);
	clear32(priv->pipehandler + PIPEHANDLER_AON_GEN,
		PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
	set32(priv->pipehandler + PIPEHANDLER_AON_GEN,
	      PIPEHANDLER_AON_GEN_DWC3_RESET_N);

	return 0;
}

static const struct reset_ops apple_t6050_combo_reset_ops = {
	.of_xlate = apple_t6050_combo_reset_of_xlate,
	.rst_assert = apple_t6050_combo_assert,
	.rst_deassert = apple_t6050_combo_deassert,
};

static int apple_t6050_combo_pd_enable(struct udevice *dev, const char *name,
				       struct power_domain *pd, bool *ok)
{
	int ret;

	ret = power_domain_get_by_name(dev, pd, name);
	if (ret)
		return ret;

	*ok = true;
	ret = power_domain_on(pd);
	if (ret && ret != -EALREADY)
		return ret;

	return 0;
}

static int apple_t6050_combo_bind(struct udevice *dev)
{
	struct udevice *child;

	return device_bind(dev, &apple_t6050_combo_phy_driver,
			   "apple-t6050-combo-phy", NULL, dev_ofnode(dev),
			   &child);
}

static int apple_t6050_combo_probe(struct udevice *dev)
{
	struct apple_t6050_combo_priv *priv = dev_get_priv(dev);
	fdt_size_t size;
	int ret;

	priv->usb2phy = dev_read_addr_size_name_ptr(dev, "usb2phy",
						    &priv->usb2phy_size);
	if (!priv->usb2phy || !IS_ALIGNED((uintptr_t)priv->usb2phy, sizeof(u32)) ||
	    priv->usb2phy_size < USB2PHY_MISCTUNE + sizeof(u32))
		return -EINVAL;

	priv->usb2_digital = dev_read_addr_size_name_ptr(dev, "usb2-digital",
							 &size);
	if (!priv->usb2_digital ||
	    !IS_ALIGNED((uintptr_t)priv->usb2_digital, sizeof(u32)) ||
	    size < sizeof(u32))
		return -EINVAL;

	priv->pipehandler = dev_read_addr_size_name_ptr(dev, "pipehandler",
							&size);
	if (!priv->pipehandler ||
	    !IS_ALIGNED((uintptr_t)priv->pipehandler, sizeof(u32)) ||
	    size < PIPEHANDLER_NONSELECTED_OVERRIDE + sizeof(u32))
		return -EINVAL;

	/* Power only usb-aon, common, and usb; leave wrapper/DP domains off. */
	ret = apple_t6050_combo_pd_enable(dev, "usb-aon", &priv->pd_aon,
					  &priv->pd_aon_ok);
	if (ret)
		goto err;

	ret = apple_t6050_combo_pd_enable(dev, "common", &priv->pd_common,
					  &priv->pd_common_ok);
	if (ret)
		goto err;

	ret = apple_t6050_combo_pd_enable(dev, "usb", &priv->pd_usb,
					  &priv->pd_usb_ok);
	if (ret)
		goto err;

	return 0;

err:
	if (priv->pd_usb_ok)
		power_domain_free(&priv->pd_usb);
	if (priv->pd_common_ok)
		power_domain_free(&priv->pd_common);
	if (priv->pd_aon_ok)
		power_domain_free(&priv->pd_aon);
	priv->pd_usb_ok = false;
	priv->pd_common_ok = false;
	priv->pd_aon_ok = false;
	return ret;
}

static int apple_t6050_combo_remove(struct udevice *dev)
{
	struct apple_t6050_combo_priv *priv = dev_get_priv(dev);

	clear32(priv->pipehandler + PIPEHANDLER_AON_GEN,
		PIPEHANDLER_AON_GEN_DWC3_RESET_N);
	set32(priv->pipehandler + PIPEHANDLER_AON_GEN,
	      PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
	apple_t6050_combo_usb2_stop(priv);

	if (priv->pd_usb_ok)
		power_domain_free(&priv->pd_usb);
	if (priv->pd_common_ok)
		power_domain_free(&priv->pd_common);
	if (priv->pd_aon_ok)
		power_domain_free(&priv->pd_aon);
	priv->pd_usb_ok = false;
	priv->pd_common_ok = false;
	priv->pd_aon_ok = false;

	return 0;
}

static const struct udevice_id apple_t6050_combo_phy_ids[] = {
	{ .compatible = "apple,t6050-combo-phy" },
	{ }
};

U_BOOT_DRIVER(apple_t6050_combo_reset) = {
	.name = "apple-t6050-combo-reset",
	.id = UCLASS_RESET,
	.of_match = apple_t6050_combo_phy_ids,
	.ops = &apple_t6050_combo_reset_ops,
	.bind = apple_t6050_combo_bind,
	.probe = apple_t6050_combo_probe,
	.remove = apple_t6050_combo_remove,
	.priv_auto = sizeof(struct apple_t6050_combo_priv),
	/* Leave wrapper/DP domains off; keep USB2/reset alive through host remove. */
	.flags = DM_FLAG_DEFAULT_PD_CTRL_OFF | DM_FLAG_OS_PREPARE | DM_FLAG_VITAL,
};
