/* SPDX-License-Identifier: MIT */
#ifndef _APPLE_SN201202X_H
#define _APPLE_SN201202X_H

#include <dm/ofnode.h>

struct udevice;

/* What apple_sn201202x_host_power() knows about the port's partner */
#define APPLE_SN201202X_EMPTY		0	/* there is none */
#define APPLE_SN201202X_ATTACHED	1	/* it attached to a port powered here */
#define APPLE_SN201202X_KEPT		2	/* nothing: the port was left as it is */

/**
 * apple_sn201202x_get_by_phy() - the port controller of a Type-C PHY's port
 * @phy:	the PHY's node
 * @devp:	the controller's device, probed
 * Return: 0, or -ENOENT if the device tree gives the PHY no such controller
 */
int apple_sn201202x_get_by_phy(ofnode phy, struct udevice **devp);

/**
 * apple_sn201202x_host_power() - power the port's partner for the port's host
 * @dev:	the controller
 *
 * Takes a controller in its boot power state to S0 and waits for a partner to
 * attach. A controller found in S0, or not in its plain application mode, is
 * left as it is. Called again for a controller it took to S0 before, it only
 * tells whether a partner is attached.
 *
 * Return: one of APPLE_SN201202X_*, or a negative errno if the controller did
 * not answer as expected
 */
int apple_sn201202x_host_power(struct udevice *dev);

/**
 * apple_sn201202x_host_attach() - wake the controller and let a partner settle
 * @dev:	the controller
 *
 * For a host that starts its PHY after the attach: apple_sn201202x_host_power(),
 * then a wait of at most half a second for a partner, and with a partner until
 * one second has passed since it was first seen. The first call wakes all
 * controllers on the bus: empty ports share the first wait, and partners that
 * are there by then the second. A later start does not wait again for a partner
 * that the start before saw; one swapped in between is not told apart.
 *
 * Return: APPLE_SN201202X_ATTACHED or APPLE_SN201202X_EMPTY, or a negative
 * errno if the controller did not answer as expected
 */
int apple_sn201202x_host_attach(struct udevice *dev);

/**
 * apple_sn201202x_host_power_off() - end what apple_sn201202x_host_power() did
 * @dev:	the controller
 *
 * Sends a controller that apple_sn201202x_host_power() took to S0 back to its
 * boot power state, where its partner has no power. Any other controller, and
 * one whose partner supplies the machine, is left as it is.
 *
 * It returns while the controller is still restarting. The next
 * apple_sn201202x_host_power() and the removal of @dev wait for that.
 *
 * Return: 0, or a negative errno if the controller did not answer
 */
int apple_sn201202x_host_power_off(struct udevice *dev);

#endif
