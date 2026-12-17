// SPDX-License-Identifier: GPL-2.0+
/*
 * Copyright (C) 2021 Mark Kettenis <kettenis@openbsd.org>
 */

#include <asm/io.h>
#include <dm.h>
#include <dm/device_compat.h>
#include <dm/device-internal.h>
#include <linux/err.h>
#include <linux/bitfield.h>
#include <power-domain-uclass.h>
#include <reset-uclass.h>
#include <regmap.h>
#include <syscon.h>

#define APPLE_PMGR_RESET	BIT(31)
#define APPLE_PMGR_AUTO_ENABLE	BIT(28)
#define APPLE_PMGR_DEV_DISABLE	BIT(10)
#define APPLE_PMGR_WAS_CLKGATED	BIT(9)
#define APPLE_PMGR_WAS_PWRGATED BIT(8)
#define APPLE_PMGR_PS_ACTUAL	GENMASK(7, 4)
#define APPLE_PMGR_PS_TARGET	GENMASK(3, 0)

#define APPLE_PMGR_FLAGS	(APPLE_PMGR_WAS_CLKGATED | APPLE_PMGR_WAS_PWRGATED)

#define APPLE_PMGR_PS_ACTIVE	0xf
#define APPLE_PMGR_PS_PWRGATE	0x0

/*
 * Bound on one requested PS_TARGET -> PS_ACTUAL transition, in
 * milliseconds: regmap_read_poll_timeout() takes milliseconds and counts
 * them with get_timer().  U-Boot is often the first to power a domain up
 * from off (ATC, PCIe, DART), so use the bound aura's pmgr uses for that,
 * 10 ms (PMGR_POLL_TIMEOUT), which is also Linux's parent-domain bound
 * (APPLE_PMGR_PS_PARENT_TIMEOUT in drivers/pmdomain/apple/pmgr-pwrstate.c).
 * Linux's 100 us per-domain bound applies to domains that are already
 * clocked.  A healthy domain returns long before this; only a stuck one
 * waits it out, and inherited active domains return early in
 * apple_pmgr_ps_set() and are never timed here.
 */
#define APPLE_PMGR_PS_SET_TIMEOUT_MS	10

struct apple_pmgr_priv {
	struct regmap *regmap;
	u32 offset;		/* offset within regmap for this domain */
};

static int apple_reset_of_xlate(struct reset_ctl *reset_ctl,
				struct ofnode_phandle_args *args)
{
	if (args->args_count != 0)
		return -EINVAL;

	return 0;
}

static int apple_reset_assert(struct reset_ctl *reset_ctl)
{
	struct apple_pmgr_priv *priv = dev_get_priv(reset_ctl->dev->parent);
	int ret;

	ret = regmap_update_bits(priv->regmap, priv->offset,
				 APPLE_PMGR_FLAGS | APPLE_PMGR_DEV_DISABLE,
				 APPLE_PMGR_DEV_DISABLE);
	if (ret)
		return ret;

	return regmap_update_bits(priv->regmap, priv->offset,
				  APPLE_PMGR_FLAGS | APPLE_PMGR_RESET,
				  APPLE_PMGR_RESET);
}

static int apple_reset_deassert(struct reset_ctl *reset_ctl)
{
	struct apple_pmgr_priv *priv = dev_get_priv(reset_ctl->dev->parent);
	int ret;

	ret = regmap_update_bits(priv->regmap, priv->offset,
				 APPLE_PMGR_FLAGS | APPLE_PMGR_RESET, 0);
	if (ret)
		return ret;

	return regmap_update_bits(priv->regmap, priv->offset,
				  APPLE_PMGR_FLAGS | APPLE_PMGR_DEV_DISABLE, 0);
}

struct reset_ops apple_reset_ops = {
	.of_xlate = apple_reset_of_xlate,
	.rst_assert = apple_reset_assert,
	.rst_deassert = apple_reset_deassert,
};

static struct driver apple_reset_driver = {
	.name = "apple_reset",
	.id = UCLASS_RESET,
	.ops = &apple_reset_ops,
};

static int apple_pmgr_ps_set(struct power_domain *power_domain, u32 pstate)
{
	struct apple_pmgr_priv *priv = dev_get_priv(power_domain->dev);
	uint reg;
	int ret;

	ret = regmap_read(priv->regmap, priv->offset, &reg);
	if (ret)
		return ret;
	/*
	 * Match Linux's inherited-domain test.  With hardware auto-PM enabled,
	 * an active target may currently be clock- or power-gated while still
	 * satisfying an active consumer.  Rewriting the same target and waiting
	 * for ACTUAL to become ACTIVE would then fight the hardware-owned state.
	 */
	if (pstate == APPLE_PMGR_PS_ACTIVE &&
	    (FIELD_GET(APPLE_PMGR_PS_ACTUAL, reg) == pstate ||
	     (FIELD_GET(APPLE_PMGR_PS_TARGET, reg) == pstate &&
	      (reg & APPLE_PMGR_AUTO_ENABLE))))
		return 0;
	if (FIELD_GET(APPLE_PMGR_PS_ACTUAL, reg) == pstate &&
	    FIELD_GET(APPLE_PMGR_PS_TARGET, reg) == pstate)
		return 0;

	ret = regmap_update_bits(priv->regmap, priv->offset,
				 APPLE_PMGR_FLAGS | APPLE_PMGR_PS_TARGET,
				 FIELD_PREP(APPLE_PMGR_PS_TARGET, pstate));
	if (ret)
		return ret;

	ret = regmap_read_poll_timeout(priv->regmap, priv->offset, reg,
				       (FIELD_GET(APPLE_PMGR_PS_ACTUAL, reg) == pstate),
				       1, APPLE_PMGR_PS_SET_TIMEOUT_MS);
	if (ret == -ETIMEDOUT)
		dev_err(power_domain->dev,
			"power state %u timed out (register %#x)\n", pstate, reg);
	else if (ret)
		dev_err(power_domain->dev,
			"power state %u poll failed (%d)\n", pstate, ret);
	return ret;
}

static int apple_pmgr_on(struct power_domain *power_domain)
{
	return apple_pmgr_ps_set(power_domain, APPLE_PMGR_PS_ACTIVE);
}

static int apple_pmgr_of_xlate(struct power_domain *power_domain,
			       struct ofnode_phandle_args *args)
{
	if (args->args_count != 0) {
		debug("Invalid args_count: %d\n", args->args_count);
		return -EINVAL;
	}

	return 0;
}

static const struct udevice_id apple_pmgr_ids[] = {
	{ .compatible = "apple,t8103-pmgr-pwrstate" },
	{ .compatible = "apple,pmgr-pwrstate" },
	{ /* sentinel */ }
};

static int apple_pmgr_probe(struct udevice *dev)
{
	struct apple_pmgr_priv *priv = dev_get_priv(dev);
	struct udevice *child;
	int ret;

	ret = dev_power_domain_on(dev);
	if (ret)
		return ret;

	priv->regmap = syscon_get_regmap(dev->parent);
	if (IS_ERR_OR_NULL(priv->regmap))
		return priv->regmap ? PTR_ERR(priv->regmap) : -ENODEV;

	ret = dev_read_u32(dev, "reg", &priv->offset);
	if (ret < 0)
		return ret;
	if (priv->offset % sizeof(u32))
		return -EINVAL;

	/* A power-domain remove leaves its reset child bound for reprobe. */
	if (!device_find_first_child_by_uclass(dev, UCLASS_RESET, &child))
		return 0;

	return device_bind(dev, &apple_reset_driver, "apple_reset", NULL,
			   dev_ofnode(dev), &child);
}

struct power_domain_ops apple_pmgr_ops = {
	.on = apple_pmgr_on,
	.of_xlate = apple_pmgr_of_xlate,
};

U_BOOT_DRIVER(apple_pmgr) = {
	.name = "apple_pmgr",
	.id = UCLASS_POWER_DOMAIN,
	.of_match = apple_pmgr_ids,
	.ops = &apple_pmgr_ops,
	.probe = apple_pmgr_probe,
	.priv_auto = sizeof(struct apple_pmgr_priv),
};
