// SPDX-License-Identifier: MIT AND GPL-2.0-only
/*
 * Apple SN201202x USB Type-C port controller on SPMI: only what a USB host
 * needs to give the port's partner its power.
 *
 * The firmware before U-Boot hands the controller over in its boot power
 * state, where the partner is not attached and gets no power. Taking it to S0
 * powers the partner, so that is done when the port's host is about to look at
 * the port, not earlier: a device powered long before a host talks to it may
 * have given up by then. A keyboard with QMK's split firmware gives a host
 * SPLIT_USB_TIMEOUT, 2 s, to configure it and then leaves the bus.
 *
 * For the same reason a controller that was taken to S0 here goes back to its
 * boot power state when the host is done with the port. The next host, which
 * is the kernel's, then powers the partner itself.
 *
 * The register transport and the command sequence are ported from aura's
 * src/tps6598x.c and src/tps6598x_command_core.c.
 */

#include <apple_sn201202x.h>
#include <bootstage.h>
#include <dm.h>
#include <errno.h>
#include <time.h>
#include <vsprintf.h>
#include <dm/device-internal.h>
#include <dm/device_compat.h>
#include <dm/ofnode.h>
#include <linux/bitops.h>
#include <linux/delay.h>
#include <linux/kernel.h>
#include <linux/string.h>
#include <spmi/spmi-apple.h>

/* Logical registers */
#define TPS_REG_MODE		0x03
#define TPS_REG_CMD1		0x08
#define TPS_REG_DATA1		0x09
#define TPS_REG_STATUS		0x1a
#define  TPS_STATUS_PLUG_PRESENT BIT(0)
#define  TPS_STATUS_SOURCE	BIT(5)	/* the port supplies the partner */
#define TPS_REG_POWER_STATE	0x20
#define  TPS_POWER_STATE_S0	0

#define TPS_CMD_INVALID		0x444d4321	/* "!CMD" */

/* SPMI: the logical register is selected at 0x00 and then read or written at 0x20. */
#define TPS_SPMI_SELECT		0x00
#define  TPS_SPMI_SELECT_BUSY	BIT(7)
#define TPS_SPMI_DATA		0x20

#define TPS_SELECT_POLL_US	50
#define TPS_SELECT_MS		1000
#define TPS_CMD_POLL_US		100
#define TPS_CMD_MS		1500
/*
 * A controller asleep on the bus acks a command and answers with zeros until
 * it is awake: the mode is read until it is there.
 */
#define TPS_WAKE_POLL_MS	10
#define TPS_WAKE_MS		500
/*
 * From S0 to the partner's attach: 244 ms on two ports of a J873g, with a
 * full-speed and a low-speed keyboard. An empty port costs the whole wait.
 */
#define TPS_ATTACH_POLL_MS	10
#define TPS_ATTACH_MS		500
/*
 * From the first sight of a partner to the start of the PHY, on ports where
 * the attach resets the eUSB2 repeater behind the PHY. No register is known to
 * tell when the repeater is ready. After a plug Linux waits 500 ms before it
 * sets the role that starts the PHY (CD321X_DEBOUNCE_DELAY_MS in its
 * drivers/usb/typec/tipd/apple.c). On a J575c
 * a start 2 ms after the wake found no device and one after 3 s did, and the
 * power status still changed 382 ms after the wake. So: twice Linux's time.
 */
#define TPS_SETTLE_MS		1000
/* From a cold reset to the application firmware: about 350 ms on a J873g */
#define TPS_RESET_POLL_MS	10
#define TPS_RESET_MS		3000

struct sn201202x_priv {
	u8 sid;
	bool woken;	/* taken to S0 here */
	bool resetting;	/* cold reset sent, not seen to end */
	bool attached;	/* a partner was there at the last look */
	ulong attach_ms;	/* when it was first seen */
};

/*
 * What became of each controller, as boot stage records: their times show
 * when a port's partner got its power and when it attached. The records keep
 * the names by reference.
 */
enum {
	MARK_S0,	/* taken to S0 */
	MARK_ATTACH,	/* its partner attached */
	MARK_EMPTY,	/* no partner attached in time */
	MARK_KEPT,	/* found in S0 or outside its application mode: left */
	MARK_FAIL,	/* did not answer as expected */
	MARK_COUNT
};

static const char *const sn201202x_mark_fmt[MARK_COUNT] = {
	"usbc%x_s0", "usbc%x_attach", "usbc%x_empty", "usbc%x_kept", "usbc%x_fail",
};

static char sn201202x_marks[16][MARK_COUNT][16];

static void sn201202x_mark(struct udevice *dev, int what)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);

	bootstage_mark_name(BOOTSTAGE_ID_ALLOC, sn201202x_marks[priv->sid][what]);
}

static int sn201202x_select(struct udevice *dev, u8 reg)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	ulong start = get_timer(0);
	u8 val;
	int ret;

	ret = apple_spmi_zero_write(dev->parent, priv->sid, reg);
	if (ret)
		return ret;
	for (;;) {
		ret = apple_spmi_ext_read(dev->parent, priv->sid, TPS_SPMI_SELECT,
					  &val, 1);
		if (ret)
			return ret;
		if (val == reg)
			return 0;
		if (val != (reg | TPS_SPMI_SELECT_BUSY))
			return -EIO;
		if (get_timer(start) > TPS_SELECT_MS)
			return -ETIMEDOUT;
		udelay(TPS_SELECT_POLL_US);
	}
}

static int sn201202x_read(struct udevice *dev, u8 reg, void *buf, size_t len)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	int ret;

	ret = sn201202x_select(dev, reg);
	if (ret)
		return ret;

	return apple_spmi_ext_read(dev->parent, priv->sid, TPS_SPMI_DATA, buf, len);
}

static int sn201202x_write(struct udevice *dev, u8 reg, const void *buf, size_t len)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	int ret;

	ret = sn201202x_select(dev, reg);
	if (ret)
		return ret;

	return apple_spmi_ext_write(dev->parent, priv->sid, TPS_SPMI_DATA, buf, len);
}

/* A command with one byte of input and no output */
static int sn201202x_cmd(struct udevice *dev, const char *cmd, u8 arg)
{
	ulong start = get_timer(0);
	u8 raw[4];
	u32 status;
	int ret;

	ret = sn201202x_write(dev, TPS_REG_DATA1, &arg, 1);
	if (!ret)
		ret = sn201202x_write(dev, TPS_REG_CMD1, cmd, 4);
	while (!ret) {
		ret = sn201202x_read(dev, TPS_REG_CMD1, raw, sizeof(raw));
		if (ret)
			break;
		status = raw[0] | raw[1] << 8 | raw[2] << 16 | (u32)raw[3] << 24;
		if (!status)
			return 0;
		if (status == TPS_CMD_INVALID)
			return -ENOSYS;
		if (get_timer(start) > TPS_CMD_MS)
			return -ETIMEDOUT;
		udelay(TPS_CMD_POLL_US);
	}

	return ret;
}

/* The low byte of the status, which has all that is needed here */
static int sn201202x_status(struct udevice *dev)
{
	u8 raw[4];
	int ret;

	ret = sn201202x_read(dev, TPS_REG_STATUS, raw, sizeof(raw));

	return ret ? ret : raw[0];
}

static int sn201202x_plug(struct udevice *dev)
{
	int ret = sn201202x_status(dev);

	return ret < 0 ? ret : !!(ret & TPS_STATUS_PLUG_PRESENT);
}

/* Awake on the bus, with the mode it runs in */
static int sn201202x_wake(struct udevice *dev, u8 mode[4])
{
	static const u8 asleep[4];
	struct sn201202x_priv *priv = dev_get_priv(dev);
	ulong start = get_timer(0);
	int ret;

	for (;;) {
		ret = apple_spmi_wakeup(dev->parent, priv->sid);
		if (!ret) {
			mdelay(TPS_WAKE_POLL_MS);
			ret = sn201202x_read(dev, TPS_REG_MODE, mode, 4);
			if (!ret && memcmp(mode, asleep, 4))
				return 0;
		}
		if (get_timer(start) > TPS_WAKE_MS)
			return ret ? ret : -ETIMEDOUT;
	}
}

/*
 * After a cold reset: until the application firmware runs again, in the boot
 * power state.
 */
static int sn201202x_reset_wait(struct udevice *dev)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	ulong start = get_timer(0);
	u8 mode[4], state;

	while (priv->resetting) {
		if (!apple_spmi_wakeup(dev->parent, priv->sid) &&
		    !sn201202x_read(dev, TPS_REG_MODE, mode, sizeof(mode)) &&
		    !memcmp(mode, "APP ", sizeof(mode)) &&
		    !sn201202x_read(dev, TPS_REG_POWER_STATE, &state, 1) &&
		    state != TPS_POWER_STATE_S0)
			priv->resetting = false;
		else if (get_timer(start) > TPS_RESET_MS)
			return -ETIMEDOUT;
		else
			mdelay(TPS_RESET_POLL_MS);
	}

	return 0;
}

static int sn201202x_host_power(struct udevice *dev)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	ulong start;
	u8 mode[4], state;
	int ret;

	ret = sn201202x_reset_wait(dev);
	if (ret)
		return ret;
	ret = sn201202x_wake(dev, mode);
	if (ret)
		return ret;
	/* Outside its plain application mode the controller is somebody's debug link. */
	if (memcmp(mode, "APP ", sizeof(mode))) {
		sn201202x_mark(dev, MARK_KEPT);
		return APPLE_SN201202X_KEPT;
	}
	ret = sn201202x_read(dev, TPS_REG_POWER_STATE, &state, 1);
	if (ret)
		return ret;
	if (state == TPS_POWER_STATE_S0) {
		/*
		 * Taken to S0 here before: the host is starting again, and its
		 * partner is the caller's to synchronize with again. Found in
		 * S0: its partner, if any, attached before U-Boot and is left
		 * alone.
		 */
		if (priv->woken)
			return sn201202x_plug(dev);
		sn201202x_mark(dev, MARK_KEPT);
		return APPLE_SN201202X_KEPT;
	}

	/* From here on it is this driver's to put back, also if the command fails. */
	priv->woken = true;
	ret = sn201202x_cmd(dev, "SSPS", TPS_POWER_STATE_S0);
	if (!ret)
		ret = sn201202x_read(dev, TPS_REG_POWER_STATE, &state, 1);
	if (!ret && state != TPS_POWER_STATE_S0)
		ret = -EIO;
	if (ret)
		return ret;
	sn201202x_mark(dev, MARK_S0);

	start = get_timer(0);
	do {
		ret = sn201202x_plug(dev);
		if (ret < 0)
			return ret;
		if (ret) {
			sn201202x_mark(dev, MARK_ATTACH);
			return APPLE_SN201202X_ATTACHED;
		}
		mdelay(TPS_ATTACH_POLL_MS);
	} while (get_timer(start) < TPS_ATTACH_MS);
	sn201202x_mark(dev, MARK_EMPTY);

	return APPLE_SN201202X_EMPTY;
}

int apple_sn201202x_host_power(struct udevice *dev)
{
	int ret = sn201202x_host_power(dev);

	if (ret < 0)
		sn201202x_mark(dev, MARK_FAIL);

	return ret;
}

/* As sn201202x_plug(), and keep since when the partner is there */
static int sn201202x_look(struct udevice *dev)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	int ret = sn201202x_plug(dev);

	if (ret > 0 && !priv->attached)
		priv->attach_ms = get_timer(0);
	priv->attached = ret > 0;

	return ret;
}

/*
 * Wake all controllers on the bus of this one, so that their partners settle
 * at the same time. One that fails here is tried again for its own port.
 */
static void sn201202x_wake_all(struct udevice *bus)
{
	struct udevice *dev;
	u8 mode[4];

	device_foreach_child(dev, bus) {
		if (device_is_compatible(dev, "apple,sn201202x") &&
		    !device_probe(dev) && !sn201202x_wake(dev, mode))
			sn201202x_look(dev);
	}
}

int apple_sn201202x_host_attach(struct udevice *dev)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	static bool started;
	static ulong start;
	ulong settled;
	int ret;

	if (!started) {
		started = true;
		sn201202x_wake_all(dev->parent);
		start = get_timer(0);
	}
	ret = apple_sn201202x_host_power(dev);
	if (ret < 0)
		return ret;
	for (;;) {
		ret = sn201202x_look(dev);
		if (ret < 0)
			return ret;
		if (ret)
			break;
		if (get_timer(start) >= TPS_ATTACH_MS)
			return APPLE_SN201202X_EMPTY;
		mdelay(TPS_ATTACH_POLL_MS);
	}
	settled = get_timer(priv->attach_ms);
	if (settled < TPS_SETTLE_MS)
		mdelay(TPS_SETTLE_MS - settled);

	return APPLE_SN201202X_ATTACHED;
}

int apple_sn201202x_host_power_off(struct udevice *dev)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	int ret;

	if (!priv->woken)
		return 0;
	ret = sn201202x_status(dev);
	if (ret < 0)
		return ret;
	/* Do not cut off a partner that supplies this machine. */
	if ((ret & TPS_STATUS_PLUG_PRESENT) && !(ret & TPS_STATUS_SOURCE))
		return 0;
	/*
	 * A cold reset, as the stage before U-Boot does it. It ends the command
	 * register's contents too, so what tells that it is over is the state
	 * the controller comes up in.
	 */
	ret = sn201202x_write(dev, TPS_REG_CMD1, "Gaid", 4);
	if (ret)
		return ret;
	priv->woken = false;
	priv->resetting = true;

	return 0;
}

/*
 * The graph: the PHY's port 0 goes to port 1 of the controller's connector,
 * four nodes below the controller (connector/ports/port@1/endpoint).
 */
int apple_sn201202x_get_by_phy(ofnode phy, struct udevice **devp)
{
	ofnode node;
	int i;

	node = ofnode_find_subnode(phy, "ports");
	if (ofnode_valid(node))
		node = ofnode_find_subnode(node, "port@0");
	else
		node = ofnode_find_subnode(phy, "port");
	if (!ofnode_valid(node))
		return -ENOENT;
	node = ofnode_find_subnode(node, "endpoint");
	if (!ofnode_valid(node))
		return -ENOENT;
	node = ofnode_parse_phandle(node, "remote-endpoint", 0);
	for (i = 0; i < 4 && ofnode_valid(node); i++)
		node = ofnode_get_parent(node);
	if (!ofnode_valid(node) ||
	    !ofnode_device_is_compatible(node, "apple,sn201202x"))
		return -ENOENT;

	return uclass_get_device_by_ofnode(UCLASS_MISC, node, devp);
}

static int sn201202x_probe(struct udevice *dev)
{
	struct sn201202x_priv *priv = dev_get_priv(dev);
	u32 sid;
	int ret, i;

	ret = dev_read_u32_index(dev, "reg", 0, &sid);
	if (ret)
		return ret;
	if (sid > 0xf)
		return -EINVAL;
	priv->sid = sid;
	for (i = 0; i < MARK_COUNT; i++)
		snprintf(sn201202x_marks[sid][i], sizeof(sn201202x_marks[sid][i]),
			 sn201202x_mark_fmt[i], sid);

	return 0;
}

/*
 * The OS gets a controller that runs. The hosts have sent their resets by now
 * (DM_FLAG_VITAL: this device is removed after them), so these run in parallel.
 */
static int sn201202x_remove(struct udevice *dev)
{
	int ret = sn201202x_reset_wait(dev);

	if (ret)
		dev_warn(dev, "still in reset (%d)\n", ret);

	return 0;
}

static const struct udevice_id sn201202x_ids[] = {
	{ .compatible = "apple,sn201202x" },
	{ }
};

U_BOOT_DRIVER(apple_sn201202x) = {
	.name = "apple-sn201202x",
	.id = UCLASS_MISC,
	.of_match = sn201202x_ids,
	.probe = sn201202x_probe,
	.remove = sn201202x_remove,
	.priv_auto = sizeof(struct sn201202x_priv),
	.flags = DM_FLAG_OS_PREPARE | DM_FLAG_VITAL,
};
