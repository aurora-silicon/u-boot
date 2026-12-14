# SPDX-License-Identifier: GPL-2.0+
"""Host ASan/UBSan tests for drivers/pci/pcie_apple.c.

Compiles the real probe/setup/remove implementation from drivers/pci/pcie_apple.c
against a faithful U-Boot devres/DM/GPIO/MMIO test harness (where devm_kzalloc()
returns an interior pointer inside struct devres, matching drivers/core/devres.c
under CONFIG_DEVRES=y) and verifies:

- apple_pcie_remove() releases ports via devm_kfree() + list_del() instead of
  passing an interior devm_kzalloc() pointer to free().
- apple_pcie_setup_port() frees the reset GPIO and port allocation on every
  error path and clears PHY_LANE_CTL_CFGACC on refclk timeout.
- apple_pcie_probe() rolls back previously initialized ports when a later port
  fails setup, and skips apple,t8140-pcie with -ENODEV.
"""
from pathlib import Path
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[3]


def _extract_production():
    text = (REPO / "drivers/pci/pcie_apple.c").read_text()
    start = text.index("#define CORE_RC_PHYIF_CTL")
    end = text.index("static const struct udevice_id apple_pcie_of_match[]")
    return text[start:end]


HARNESS_HEAD = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
typedef unsigned int uint;
typedef unsigned long ulong;
typedef uint64_t fdt_addr_t;
typedef u32 pci_dev_t;
typedef int gfp_t;

#define __iomem
#define GFP_KERNEL 0
#define BIT(nr) (1UL << (nr))
#define GENMASK(h, l) (((~0UL) - (1UL << (l)) + 1) & (~0UL >> (64 - 1 - (h))))
#define FDT_ADDR_T_NONE ((fdt_addr_t)-1ULL)
#define FDT_PCI_SPACE_CONFIG 0

#define PCI_BUS(d) (((d) >> 16) & 0xff)
#define PCI_DEV(d) (((d) >> 11) & 0x1f)
#define PCI_FUNC(d) (((d) >> 8) & 0x7)
#define PCIE_ECAM_OFFSET(bus, dev, func, off) \
	(((bus) << 20) | ((dev) << 15) | ((func) << 12) | (off))

enum pci_size_t { PCI_SIZE_8, PCI_SIZE_16, PCI_SIZE_32 };

struct list_head {
	struct list_head *next, *prev;
};

static inline void INIT_LIST_HEAD(struct list_head *list)
{
	list->next = list;
	list->prev = list;
}

static inline void list_add_tail(struct list_head *new_node, struct list_head *head)
{
	struct list_head *prev = head->prev;
	head->prev = new_node;
	new_node->next = head;
	new_node->prev = prev;
	prev->next = new_node;
}

static inline void list_del(struct list_head *entry)
{
	entry->prev->next = entry->next;
	entry->next->prev = entry->prev;
	entry->next = NULL;
	entry->prev = NULL;
}

static inline int list_empty(const struct list_head *head)
{
	return head->next == head;
}

#define container_of(ptr, type, member) \
	((type *)((char *)(ptr) - offsetof(type, member)))

#define list_entry(ptr, type, member) container_of(ptr, type, member)

#define list_for_each_entry_safe(pos, n, head, member) \
	for (pos = list_entry((head)->next, typeof(*pos), member), \
	     n = list_entry(pos->member.next, typeof(*pos), member); \
	     &pos->member != (head); \
	     pos = n, n = list_entry(n->member.next, typeof(*n), member))

struct fdt_pci_addr {
	u32 phys_hi;
	u32 phys_mid;
	u32 phys_lo;
};

typedef struct {
	int idx;
} ofnode;

struct gpio_desc {
	int id;
	int active;
	int val;
};

struct udevice {
	void *priv;
	ulong driver_data;
	const char *compat;
	struct list_head devres_head;
};

struct dm_pci_ops {
	int (*read_config)(const struct udevice *bus, pci_dev_t bdf,
			   uint offset, ulong *valuep, enum pci_size_t size);
	int (*write_config)(struct udevice *bus, pci_dev_t bdf,
			    uint offset, ulong value, enum pci_size_t size);
};

/* Faithful U-Boot CONFIG_DEVRES=y layout: devm_kzalloc returns interior dr->data. */
struct fake_devres {
	struct list_head entry;
	size_t size;
	unsigned long long data[];
};

static int fail_devm_alloc_on;
static int devm_alloc_calls;
static int devres_live_count;

static void *devm_kzalloc(struct udevice *dev, size_t size, gfp_t gfp)
{
	(void)gfp;
	devm_alloc_calls++;
	if (fail_devm_alloc_on && devm_alloc_calls == fail_devm_alloc_on)
		return NULL;
	struct fake_devres *dr = calloc(1, sizeof(*dr) + size);
	if (!dr)
		return NULL;
	dr->size = size;
	list_add_tail(&dr->entry, &dev->devres_head);
	devres_live_count++;
	return dr->data;
}

static __attribute__((unused)) void devm_kfree(struct udevice *dev, void *ptr)
{
	struct fake_devres *dr, *tmp;
	if (!ptr)
		return;
	list_for_each_entry_safe(dr, tmp, &dev->devres_head, entry) {
		if ((void *)dr->data == ptr) {
			list_del(&dr->entry);
			devres_live_count--;
			free(dr);
			return;
		}
	}
	fprintf(stderr, "devm_kfree: unknown pointer %p\n", ptr);
	abort();
}

static void devres_release_all(struct udevice *dev)
{
	struct fake_devres *dr, *tmp;
	list_for_each_entry_safe(dr, tmp, &dev->devres_head, entry) {
		list_del(&dr->entry);
		devres_live_count--;
		free(dr);
	}
}

/* Fake MMIO register space for core + up to 2 ports + 2 PHYs */
static u8 fake_core[0x100000];
static u8 fake_cfg[0x1000];
static u8 fake_port[2][0x1000];
static u8 fake_phy[2][0x1000];

static u32 readl_relaxed(const volatile void *addr)
{
	u32 v;
	memcpy(&v, (const void *)addr, sizeof(v));
	return v;
}

static void writel_relaxed(u32 val, volatile void *addr)
{
	memcpy((void *)addr, &val, sizeof(val));
}

static int poll_fail_offset = -1; /* >= 0: fail poll on matching offset */

static int fake_poll_reg(const volatile void *addr, u32 *valp, u32 mask)
{
	uintptr_t p = (uintptr_t)addr;
	int off = -1;
	for (int i = 0; i < 2; i++) {
		if (p >= (uintptr_t)fake_port[i] && p < (uintptr_t)fake_port[i] + sizeof(fake_port[i]))
			off = (int)(p - (uintptr_t)fake_port[i]);
		if (p >= (uintptr_t)fake_phy[i] && p < (uintptr_t)fake_phy[i] + sizeof(fake_phy[i]))
			off = (int)(p - (uintptr_t)fake_phy[i]);
	}
	if (poll_fail_offset >= 0 && off == poll_fail_offset) {
		*valp = readl_relaxed(addr) & ~mask;
		return -ETIMEDOUT;
	}
	u32 v = readl_relaxed(addr) | mask;
	writel_relaxed(v, (volatile void *)addr);
	*valp = v;
	return 0;
}

#define readl_poll_sleep_timeout(addr, val, cond, sleep_us, timeout_us) \
	({ \
		(void)(sleep_us); (void)(timeout_us); \
		u32 _mask = 0; \
		int _r; \
		if (strstr(#cond, "REFCLK0ACK")) _mask = PHY_LANE_CFG_REFCLK0ACK; \
		else if (strstr(#cond, "REFCLK1ACK")) _mask = PHY_LANE_CFG_REFCLK1ACK; \
		else if (strstr(#cond, "PORT_STATUS_READY")) _mask = PORT_STATUS_READY; \
		else if (strstr(#cond, "PORT_LINKSTS_UP")) _mask = PORT_LINKSTS_UP; \
		_r = fake_poll_reg((addr), &(val), _mask); \
		_r; \
	})

static void udelay(unsigned long us) { (void)us; }

static void *dev_get_priv(const struct udevice *dev) { return dev->priv; }
static ulong dev_get_driver_data(const struct udevice *dev) { return dev->driver_data; }
static bool device_is_compatible(const struct udevice *dev, const char *compat)
{
	return dev->compat && strcmp(dev->compat, compat) == 0;
}
static void dev_err(struct udevice *dev, const char *fmt, ...) { (void)dev; (void)fmt; }
static void *map_sysmem(fdt_addr_t addr, unsigned long len)
{
	(void)len;
	return (void *)(uintptr_t)addr;
}

static int pci_generic_mmap_read_config(const struct udevice *bus,
	int (*addr_fn)(const struct udevice *, pci_dev_t, uint, void **),
	pci_dev_t bdf, uint offset, ulong *valuep, enum pci_size_t size)
{
	(void)bus; (void)addr_fn; (void)bdf; (void)offset; (void)size;
	*valuep = 0;
	return 0;
}

static int pci_generic_mmap_write_config(struct udevice *bus,
	int (*addr_fn)(const struct udevice *, pci_dev_t, uint, void **),
	pci_dev_t bdf, uint offset, ulong value, enum pci_size_t size)
{
	(void)bus; (void)addr_fn; (void)bdf; (void)offset; (void)value; (void)size;
	return 0;
}

/* Fake DT ports + GPIO tracking */
struct fake_port_cfg {
	bool enabled;
	int pci_dev;
	bool has_reg_in_setup;
	bool has_port_addr;
	bool has_phy_addr;
	int gpio_err;
};

static struct fake_port_cfg port_cfgs[2];
static int num_ports;
static int pci_addr_calls[2];

static ofnode dev_ofnode(const struct udevice *dev) { (void)dev; return (ofnode){0}; }
static ofnode ofnode_first_subnode(ofnode node)
{
	(void)node;
	return (ofnode){ num_ports > 0 ? 0 : -1 };
}
static ofnode ofnode_next_subnode(ofnode node)
{
	return (ofnode){ (node.idx >= 0 && node.idx + 1 < num_ports) ? node.idx + 1 : -1 };
}
static bool ofnode_valid(ofnode node) { return node.idx >= 0 && node.idx < num_ports; }
static bool ofnode_is_enabled(ofnode node) { return port_cfgs[node.idx].enabled; }

static int ofnode_read_pci_addr(ofnode node, int type, const char *name,
				struct fdt_pci_addr *addr, void *size)
{
	(void)type; (void)name; (void)size;
	int i = node.idx;
	pci_addr_calls[i]++;
	if (pci_addr_calls[i] > 1 && !port_cfgs[i].has_reg_in_setup)
		return -EINVAL;
	memset(addr, 0, sizeof(*addr));
	addr->phys_hi = (u32)port_cfgs[i].pci_dev << 11;
	return 0;
}

static fdt_addr_t dev_read_addr_index(const struct udevice *dev, int index)
{
	(void)dev;
	if (index == 0)
		return (fdt_addr_t)(uintptr_t)fake_cfg;
	if (index == 1)
		return (fdt_addr_t)(uintptr_t)fake_core;
	int p = index - 2;
	if (p >= 0 && p < 2 && port_cfgs[p].has_port_addr)
		return (fdt_addr_t)(uintptr_t)fake_port[p];
	return FDT_ADDR_T_NONE;
}

static fdt_addr_t dev_read_addr_name(const struct udevice *dev, const char *name)
{
	(void)dev;
	if (strcmp(name, "port0") == 0 && port_cfgs[0].has_port_addr)
		return (fdt_addr_t)(uintptr_t)fake_port[0];
	if (strcmp(name, "port1") == 0 && port_cfgs[1].has_port_addr)
		return (fdt_addr_t)(uintptr_t)fake_port[1];
	if (strcmp(name, "phy0") == 0 && port_cfgs[0].has_phy_addr)
		return (fdt_addr_t)(uintptr_t)fake_phy[0];
	if (strcmp(name, "phy1") == 0 && port_cfgs[1].has_phy_addr)
		return (fdt_addr_t)(uintptr_t)fake_phy[1];
	return FDT_ADDR_T_NONE;
}

static int gpios_active;
static int gpios_requested;
static int gpios_freed;

static int gpio_request_by_name_nodev(ofnode node, const char *name, int index,
				      struct gpio_desc *desc, int flags)
{
	(void)name; (void)index; (void)flags;
	if (port_cfgs[node.idx].gpio_err)
		return port_cfgs[node.idx].gpio_err;
	desc->id = node.idx + 1;
	desc->active = 1;
	desc->val = 0;
	gpios_active++;
	gpios_requested++;
	return 0;
}

static int dm_gpio_set_value(const struct gpio_desc *desc, int value)
{
	assert(desc->active);
	((struct gpio_desc *)desc)->val = value;
	return 0;
}

static int gpio_free_list_nodev(struct gpio_desc *list, int count)
{
	for (int i = 0; i < count; i++) {
		assert(list[i].active);
		list[i].active = 0;
		gpios_active--;
		gpios_freed++;
	}
	return 0;
}
'''

HARNESS_MAIN = r'''
static void reset_env(void)
{
	memset(fake_core, 0, sizeof(fake_core));
	memset(fake_cfg, 0, sizeof(fake_cfg));
	memset(fake_port, 0, sizeof(fake_port));
	memset(fake_phy, 0, sizeof(fake_phy));
	memset(port_cfgs, 0, sizeof(port_cfgs));
	memset(pci_addr_calls, 0, sizeof(pci_addr_calls));
	num_ports = 0;
	fail_devm_alloc_on = 0;
	devm_alloc_calls = 0;
	devres_live_count = 0;
	poll_fail_offset = -1;
	gpios_active = 0;
	gpios_requested = 0;
	gpios_freed = 0;
}

static void init_dev(struct udevice *dev, struct apple_pcie_priv *priv,
		     const struct reg_info *hw, const char *compat)
{
	memset(dev, 0, sizeof(*dev));
	memset(priv, 0, sizeof(*priv));
	dev->priv = priv;
	dev->driver_data = (ulong)hw;
	dev->compat = compat;
	INIT_LIST_HEAD(&dev->devres_head);
}

static void test_probe_and_remove_clean(void)
{
	struct udevice dev;
	struct apple_pcie_priv priv;

	/* Test both T8103 and T602x hw tables */
	const struct reg_info *tables[] = { &t8103_hw, &t602x_hw };
	for (int t = 0; t < 2; t++) {
		reset_env();
		init_dev(&dev, &priv, tables[t], "apple,pcie");
		num_ports = 2;
		for (int i = 0; i < 2; i++) {
			port_cfgs[i] = (struct fake_port_cfg){
				.enabled = true,
				.pci_dev = i,
				.has_reg_in_setup = true,
				.has_port_addr = true,
				.has_phy_addr = true,
			};
		}

		assert(apple_pcie_probe(&dev) == 0);
		assert(gpios_active == 2);
		assert(devres_live_count == 2);

		/* Remove must use devm_kfree() (not free() on interior dr->data) and unlink list */
		assert(apple_pcie_remove(&dev) == 0);
		assert(gpios_active == 0);
		assert(devres_live_count == 0);
		assert(list_empty(&priv.ports));

		/* Second remove & devres_release_all must be safe no-ops */
		assert(apple_pcie_remove(&dev) == 0);
		devres_release_all(&dev);
		assert(devres_live_count == 0);
	}
}

static void test_setup_port_error_cleanup(void)
{
	struct udevice dev;
	struct apple_pcie_priv priv;

	/* Case 1: devm_kzalloc OOM must free requested reset GPIO */
	reset_env();
	init_dev(&dev, &priv, &t8103_hw, "apple,pcie");
	num_ports = 1;
	port_cfgs[0] = (struct fake_port_cfg){
		.enabled = true, .pci_dev = 0, .has_reg_in_setup = true,
		.has_port_addr = true, .has_phy_addr = true,
	};
	fail_devm_alloc_on = 1;
	assert(apple_pcie_probe(&dev) == -ENOMEM);
	assert(gpios_requested == 1 && gpios_active == 0);
	assert(devres_live_count == 0);

	/* Case 2: missing port reg addr must free GPIO + port */
	reset_env();
	init_dev(&dev, &priv, &t8103_hw, "apple,pcie");
	num_ports = 1;
	port_cfgs[0] = (struct fake_port_cfg){
		.enabled = true, .pci_dev = 0, .has_reg_in_setup = true,
		.has_port_addr = false, .has_phy_addr = true,
	};
	assert(apple_pcie_probe(&dev) == -EINVAL);
	assert(gpios_requested == 1 && gpios_active == 0);
	assert(devres_live_count == 0);

	/* Case 3: ofnode_read_pci_addr failure inside setup_port must free GPIO + port */
	reset_env();
	init_dev(&dev, &priv, &t8103_hw, "apple,pcie");
	num_ports = 1;
	port_cfgs[0] = (struct fake_port_cfg){
		.enabled = true, .pci_dev = 0, .has_reg_in_setup = false,
		.has_port_addr = true, .has_phy_addr = true,
	};
	assert(apple_pcie_probe(&dev) == -EINVAL);
	assert(gpios_requested == 1 && gpios_active == 0);
	assert(devres_live_count == 0);

	/* Case 4: REFCLK timeout must clear PHY_LANE_CTL_CFGACC and free GPIO + port */
	reset_env();
	init_dev(&dev, &priv, &t8103_hw, "apple,pcie");
	num_ports = 1;
	port_cfgs[0] = (struct fake_port_cfg){
		.enabled = true, .pci_dev = 0, .has_reg_in_setup = true,
		.has_port_addr = true, .has_phy_addr = true,
	};
	poll_fail_offset = PHY_LANE_CFG;
	assert(apple_pcie_probe(&dev) == -ETIMEDOUT);
	assert((readl_relaxed(fake_phy[0] + PHY_LANE_CTL) & PHY_LANE_CTL_CFGACC) == 0);
	assert(gpios_requested == 1 && gpios_active == 0);
	assert(devres_live_count == 0);

	/* Case 5: PORT_STATUS_READY timeout must free GPIO + port */
	reset_env();
	init_dev(&dev, &priv, &t8103_hw, "apple,pcie");
	num_ports = 1;
	port_cfgs[0] = (struct fake_port_cfg){
		.enabled = true, .pci_dev = 0, .has_reg_in_setup = true,
		.has_port_addr = true, .has_phy_addr = true,
	};
	poll_fail_offset = PORT_STATUS;
	assert(apple_pcie_probe(&dev) == -ETIMEDOUT);
	assert(gpios_requested == 1 && gpios_active == 0);
	assert(devres_live_count == 0);
}

static void test_partial_probe_rollback(void)
{
	struct udevice dev;
	struct apple_pcie_priv priv;

	/* Port 0 succeeds, Port 1 fails: Port 0's GPIO & devm port must be released */
	reset_env();
	init_dev(&dev, &priv, &t8103_hw, "apple,pcie");
	num_ports = 2;
	port_cfgs[0] = (struct fake_port_cfg){
		.enabled = true, .pci_dev = 0, .has_reg_in_setup = true,
		.has_port_addr = true, .has_phy_addr = true,
	};
	port_cfgs[1] = (struct fake_port_cfg){
		.enabled = true, .pci_dev = 1, .has_reg_in_setup = true,
		.has_port_addr = false, .has_phy_addr = true,
	};
	assert(apple_pcie_probe(&dev) == -EINVAL);
	assert(gpios_requested == 2 && gpios_active == 0);
	assert(devres_live_count == 0);
	assert(list_empty(&priv.ports));
	devres_release_all(&dev);
}

static void test_t8140_skipped(void)
{
	struct udevice dev;
	struct apple_pcie_priv priv;

	reset_env();
	init_dev(&dev, &priv, &t8103_hw, "apple,t8140-pcie");
	num_ports = 1;
	port_cfgs[0] = (struct fake_port_cfg){
		.enabled = true, .pci_dev = 0, .has_reg_in_setup = true,
		.has_port_addr = true, .has_phy_addr = true,
	};
	assert(apple_pcie_probe(&dev) == -ENODEV);
	assert(gpios_requested == 0 && devres_live_count == 0);
}

int main(int argc, char **argv)
{
	const char *which = argc > 1 ? argv[1] : "all";
	if (!strcmp(which, "remove") || !strcmp(which, "all"))
		test_probe_and_remove_clean();
	if (!strcmp(which, "setup_errors") || !strcmp(which, "all"))
		test_setup_port_error_cleanup();
	if (!strcmp(which, "partial_probe") || !strcmp(which, "all"))
		test_partial_probe_rollback();
	if (!strcmp(which, "t8140") || !strcmp(which, "all"))
		test_t8140_skipped();
	puts("pcie_apple: ok");
	return 0;
}
'''


def _build(tmp_path):
    src = tmp_path / "test_pcie_apple.c"
    src.write_text(HARNESS_HEAD + "\n" + _extract_production() + "\n" + HARNESS_MAIN)
    binary = tmp_path / "test_pcie_apple"
    subprocess.run(
        ["cc", "-std=gnu11", "-O1", "-g", "-Wall", "-Wextra", "-Werror",
         "-Wno-unused-const-variable",
         "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
         str(src), "-o", str(binary)],
        check=True,
    )
    return binary


@pytest.mark.parametrize("case", ["remove", "setup_errors", "partial_probe", "t8140"])
def test_pcie_apple(tmp_path, case):
    result = subprocess.run([str(_build(tmp_path)), case], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "pcie_apple: ok" in result.stdout
