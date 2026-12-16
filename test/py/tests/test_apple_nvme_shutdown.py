# SPDX-License-Identifier: GPL-2.0+
"""Exercise the Apple NVMe handoff with a virtual clock and fake MMIO."""

from pathlib import Path
import subprocess


def function(source, name):
    start = source.index(f'static int {name}(')
    return source[start:source.index('\n}', start) + 2]


def test_apple_nvme_shutdown(tmp_path):
    drivers = Path(__file__).resolve().parents[3] / 'drivers' / 'nvme'
    wait = function((drivers / 'nvme.c').read_text(), 'nvme_wait_csts')
    remove = function((drivers / 'nvme_apple.c').read_text(), 'apple_nvme_remove')
    unit = tmp_path / 'shutdown.c'
    unit.write_text(r"""
#include <assert.h>
#include <errno.h>
#include <setjmp.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

typedef unsigned long ulong;
typedef uint32_t u32;
#define NVME_CAP_TIMEOUT(cap) (((cap) >> 24) & 255)
#define NVME_CSTS_SHST_MASK 12
#define NVME_CSTS_SHST_CMPLT 8
#define NVME_CSTS_RDY 1
#define DIV_ROUND_UP(n,d) (((n) + (d) - 1) / (d))
#define clamp_t(t,x,l,h) ((x) < (l) ? (l) : (x) > (h) ? (h) : (x))
struct bar { u32 csts, cc; };
struct nvme_dev { struct bar *bar; u32 rtd3e_us, cap; };
static ulong ms;
static ulong get_timer(ulong start) { return ms - start; }
static int nvme_poll_ctrl(struct nvme_dev *dev) { ms++; return 0; }
static u32 readl(u32 *p) { return *p; }
""" + wait + r"""

#define APPLE_RTKIT_PWR_STATE_QUIESCED 16
#define APPLE_RTKIT_PWR_STATE_SLEEP 1
#define REG_CPU_CTRL 0
#define REG_CPU_CTRL_RUN 16
#define ANS_IOSQ_BASE 0
#define ANS_IOCQ_BASE 1
#define debug(...) ((void)0)
#define apple_nvme_qreg(p,q) (q)
#define nvme_writeq(v,p) (*(p) = (v))
#define dev_get_priv(d) ((d)->priv)
struct hw { bool post_m4, quiesce_on_remove; };
struct apple_nvme_priv {
	struct hw *hw;
	struct nvme_dev ndev;
	u32 *asc, base[2];
	bool woken;
	void *rtk, *sart;
	int resets;
};
struct udevice { const char *name; struct apple_nvme_priv *priv; };

static jmp_buf restart;
#define panic(...) longjmp(restart, 1)
static int step, fail;
static int nvme_retire_io_queues(struct udevice *d)
{
	assert(++step == 1);
	return 0;
}
static int nvme_shutdown(struct udevice *d)
{
	assert(++step == 2);
	return fail == step ? -ETIME : 0;
}
static int apple_rtkit_shutdown(void *rtk, int state)
{
	assert(++step == 3 && state == APPLE_RTKIT_PWR_STATE_SLEEP);
	return fail == step ? -ETIMEDOUT : 0;
}
static void writel(u32 x, u32 *p) { assert(++step == 4); *p = x; }
static void apple_rtkit_free(void *rtk) { assert(++step == 5); }
static void sart_free(void *sart) { assert(++step == 6); }
static void reset_assert_bulk(int *p) { assert(++step == 7); }
static void reset_deassert_bulk(int *p) { assert(++step == 8); }
static int apple_nvme_disable_post_m4(struct apple_nvme_priv *p) { abort(); }
""" + remove + r"""

int main(void)
{
	struct bar bar = {0};
	struct nvme_dev dev = { .bar = &bar, .cap = 240U << 24 };
	const u32 latency[] = { 0, 5000001, UINT32_MAX };
	const ulong expected[] = { 5000, 5001, 60000 };
	struct hw hw = {0};
	static u32 ctrl;
	static struct apple_nvme_priv priv;
	struct udevice d = { "ANS", &priv };

	for (int i = 0; i < 3; i++) {
		ms = 0;
		dev.rtd3e_us = latency[i];
		assert(nvme_wait_csts(&dev, NVME_CSTS_SHST_MASK,
				      NVME_CSTS_SHST_CMPLT) == -ETIME);
		assert(ms == expected[i]);
	}
	ms = 0;
	assert(nvme_wait_csts(&dev, NVME_CSTS_RDY, NVME_CSTS_RDY) == -ETIME);
	assert(ms == 120000);
	bar.csts = NVME_CSTS_SHST_CMPLT;
	assert(nvme_wait_csts(&dev, NVME_CSTS_SHST_MASK, NVME_CSTS_SHST_CMPLT) == 0);
	assert(ms == 120000);

	priv.hw = &hw;
	priv.asc = &ctrl;
	priv.rtk = priv.sart = &priv;
	ctrl = REG_CPU_CTRL_RUN;
	for (fail = 2; fail <= 3; fail++) {
		step = 0;
		if (!setjmp(restart)) {
			apple_nvme_remove(&d);
			assert(0);
		}
		assert(step == fail && ctrl == REG_CPU_CTRL_RUN);
		assert(priv.sart && priv.rtk);
	}
	step = fail = 0;
	assert(!apple_nvme_remove(&d));
	assert(step == 8 && !ctrl && !priv.rtk && !priv.sart);

	/* Controllers handed on live must only retire I/O queues. */
	step = 0;
	hw.post_m4 = true;
	ctrl = REG_CPU_CTRL_RUN;
	assert(!apple_nvme_remove(&d));
	assert(step == 1 && ctrl == REG_CPU_CTRL_RUN);
	return 0;
}
""")
    binary = tmp_path / 'shutdown'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Werror', str(unit),
                    '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_apple_nvme_has_post_m4(tmp_path):
    nvme_apple = (Path(__file__).resolve().parents[3] /
                  'drivers' / 'nvme' / 'nvme_apple.c').read_text()
    start = nvme_apple.index('bool apple_nvme_has_post_m4(')
    fn = nvme_apple[start:nvme_apple.index('\n}', start) + 2]
    unit = tmp_path / 'post_m4.c'
    unit.write_text(r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>

#define UCLASS_NVME 1
struct driver { int id; };
static const struct driver apple_nvme_drv = { 1 };
static const struct driver other_nvme_drv = { 2 };
#define DM_DRIVER_GET(name) (&apple_nvme_drv)

struct apple_nvme_hw { bool post_m4; };
struct udevice {
	const struct driver *driver;
	unsigned long data;
};
struct uclass {
	struct udevice *devs;
	size_t count;
};

static struct uclass test_uc;
static int uc_err;
static int uclass_get(int id, struct uclass **ucp)
{
	assert(id == UCLASS_NVME);
	if (uc_err)
		return uc_err;
	*ucp = &test_uc;
	return 0;
}
#define uclass_foreach_dev(dev, uc) \
	for (size_t _i = 0; _i < (uc)->count && ((dev) = &(uc)->devs[_i], 1); _i++)
static unsigned long dev_get_driver_data(const struct udevice *dev)
{
	return dev->data;
}
""" + fn + r"""

int main(void)
{
	struct apple_nvme_hw pre_m4 = { .post_m4 = false };
	struct apple_nvme_hw post_m4 = { .post_m4 = true };
	struct udevice only_other[] = { { &other_nvme_drv, (unsigned long)&post_m4 } };
	struct udevice only_pre[] = { { &apple_nvme_drv, (unsigned long)&pre_m4 } };
	struct udevice mixed[] = {
		{ &other_nvme_drv, (unsigned long)&post_m4 },
		{ &apple_nvme_drv, (unsigned long)&post_m4 },
	};

	uc_err = -1;
	assert(!apple_nvme_has_post_m4());

	uc_err = 0;
	test_uc.devs = NULL;
	test_uc.count = 0;
	assert(!apple_nvme_has_post_m4());

	test_uc.devs = only_other;
	test_uc.count = 1;
	assert(!apple_nvme_has_post_m4());

	test_uc.devs = only_pre;
	test_uc.count = 1;
	assert(!apple_nvme_has_post_m4());

	test_uc.devs = mixed;
	test_uc.count = 2;
	assert(apple_nvme_has_post_m4());
	return 0;
}
""")
    binary = tmp_path / 'post_m4'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    str(unit), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
