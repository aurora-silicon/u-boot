# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise Apple's direct-port USB2 reset sequencing with memory-backed registers."""
from pathlib import Path
import subprocess


def test_apple_usb2(tmp_path):
    src = (Path(__file__).resolve().parents[3] / 'drivers/phy/phy-apple-atc.c').read_text()

    def function(name):
        start = src.rindex('static ', 0, src.index(name + '('))
        return src[start:src.index('\n}', start) + 2]

    harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
typedef uint32_t u32;
typedef unsigned long fdt_size_t;
#define BIT(n) (1U << (n))
#define GENMASK(h, l) ((~0U << (l)) & (~0U >> (31 - (h))))
#define FIELD_PREP(mask, val) ((val) << __builtin_ctz(mask))
#define __iomem
#define udelay(us) ((void)0)
#define mdelay(ms) assert(false)
#define atcphy_apply_tunable(...) (assert(false), 0)
#define dev_err(...) ((void)0)
struct udevice { void *priv; };
struct reset_ctl { struct udevice *dev; };
#define dev_get_priv(dev) ((dev)->priv)
#define readl(addr) (*(u32 *)(addr))
static void writel(u32 val, void *addr);
'''
    harness += src[src.index('/* Core */'):src.index('/* Apply an "apple,tunable-')]
    for fn in ('atcphy_dwc3_reset_assert', 'atcphy_dwc3_reset_deassert',
               'atcphy_usb2_power_off', 'atcphy_usb2_power_on',
               'atcphy_setup_pipehandler_dummy', 'apple_usb2_assert',
               'apple_usb2_deassert'):
        harness += function(fn) + '\n'

    harness += r'''
static u32 pipe_regs[18], usb_regs[8];
#define PIPE(off) pipe_regs[(off) / 4]
#define USB(off) usb_regs[(off) / 4]
static int starts;

static void writel(u32 val, void *addr)
{
    if (addr == &USB(USB2PHY_SIG)) {
        assert(USB(USB2PHY_USBCTL) == USB2PHY_USBCTL_ISOLATION);
        assert(!(PIPE(PIPEHANDLER_AON_GEN) & PIPEHANDLER_AON_GEN_DWC3_RESET_N));
    }
    if (addr == &USB(USB2PHY_USBCTL) && val == USB2PHY_USBCTL_RUN) {
        assert((USB(USB2PHY_SIG) & GENMASK(6, 4)) == GENMASK(6, 4));
        assert(!(USB(USB2PHY_SIG) & USB2PHY_SIG_HOST));
        assert(PIPE(PIPEHANDLER_USB2_CONFIG) & PIPEHANDLER_USB2_CONFIG_EN);
        assert(PIPE(PIPEHANDLER_NONSELECTED_OVERRIDE) & PIPEHANDLER_DUMMY_PHY_EN);
        assert(PIPE(PIPEHANDLER_MUX_CTRL) ==
               (FIELD_PREP(PIPEHANDLER_MUX_CTRL_CLK, PIPEHANDLER_MUX_CTRL_CLK_DUMMY) |
                PIPEHANDLER_MUX_CTRL_DATA_DUMMY));
        starts++;
    }
    if (addr == &PIPE(PIPEHANDLER_AON_GEN) && (val & PIPEHANDLER_AON_GEN_DWC3_RESET_N))
        assert(USB(USB2PHY_USBCTL) == USB2PHY_USBCTL_RUN);
    *(u32 *)addr = val;
}

int main(void)
{
    struct apple_atcphy_priv priv = { .pipehandler = pipe_regs, .usb2phy = usb_regs };
    struct udevice dev = { .priv = &priv };
    struct reset_ctl rst = { .dev = &dev };

    USB(USB2PHY_SIG) = BIT(31);
    USB(USB2PHY_USBCTL) = USB2PHY_USBCTL_RUN;
    PIPE(PIPEHANDLER_AON_GEN) = PIPEHANDLER_AON_GEN_DWC3_RESET_N;
    for (int i = 0; i < 2; i++) {
        assert(!apple_usb2_assert(&rst));
        assert(!apple_usb2_deassert(&rst));
        assert(USB(USB2PHY_SIG) & BIT(31));
        assert(PIPE(PIPEHANDLER_AON_GEN) == PIPEHANDLER_AON_GEN_DWC3_RESET_N);
        assert(!apple_usb2_assert(&rst));
        assert(PIPE(PIPEHANDLER_AON_GEN) == PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
        assert(USB(USB2PHY_USBCTL) == USB2PHY_USBCTL_ISOLATION);
    }
    assert(starts == 2);
}
'''
    source = tmp_path / 'usb2.c'
    binary = tmp_path / 'usb2'
    source.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_apple_usb2_dma(tmp_path):
    """Cover one provider, two streams sharing one DART and split DARTs."""
    src = (Path(__file__).resolve().parents[3] / 'drivers/usb/host/xhci-apple.c').read_text()
    start = src.index('static int apple_xhci_check_dma(')
    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>

struct udevice {
    struct udevice *iommu;
    bool bypass;
};
struct ofnode_phandle_args { struct udevice *node; };
static struct udevice dart0, dart1;
static int num_streams;
#define dev_count_phandle_with_args(...) num_streams
#define dev_err(...) ((void)0)
#define apple_dart_is_bypass(dart) ((dart)->bypass)
#define uclass_get_device_by_ofnode(id, node, out) (*(out) = (node), 0)
#define dev_read_phandle_with_args(d, p, c, n, i, out) \
    (assert((i) == 0), (out)->node = &dart0, 0)
'''
    harness += src[start:src.index('\n}', start) + 2]
    harness += r'''

int main(void)
{
    struct udevice host = { .iommu = &dart0 };

    num_streams = 0;
    assert(apple_xhci_check_dma(&host) == -EINVAL);
    num_streams = 3;
    assert(apple_xhci_check_dma(&host) == -EINVAL);
    num_streams = 1;
    assert(!apple_xhci_check_dma(&host));
    num_streams = 2;
    assert(!apple_xhci_check_dma(&host));

    host.iommu = &dart1;
    for (int mask = 0; mask < 4; mask++) {
        dart0.bypass = mask & 1;
        dart1.bypass = mask & 2;
        assert(apple_xhci_check_dma(&host) == (mask == 3 ? 0 : -EOPNOTSUPP));
    }
    host.iommu = 0;
    assert(apple_xhci_check_dma(&host) == -EINVAL);
}
'''
    source = tmp_path / 'usb2-dma.c'
    binary = tmp_path / 'usb2-dma'
    source.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_apple_usb2_stop(tmp_path):
    """Check normal stop, forced reset and failed reset before ring cleanup."""
    host = Path(__file__).resolve().parents[3] / 'drivers/usb/host'

    def function(file, signature):
        src = (host / file).read_text()
        start = src.index(signature)
        return src[start:src.index('\n}', start) + 2] + '\n'

    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <string.h>
typedef unsigned int u32;
struct regs { u32 or_usbsts, irq_pending; };
struct xhci_ctrl { struct regs *hcor, *ir_set; };
struct apple_xhci_plat { int reset, phys; };
struct udevice { struct apple_xhci_plat plat; struct xhci_ctrl ctrl; };
#define dev_get_plat(dev) (&(dev)->plat)
#define dev_get_priv(dev) (&(dev)->ctrl)
#define dev_warn(...) ((void)0)
#define debug(...) ((void)0)
#define STS_EINT 8
#define ER_IRQ_DISABLE(val) ((val) & ~2U)
static int stop_error, assert_error, phy_error, free_error;
static char trace[32];
static void record(char event) { trace[strlen(trace)] = event; }
static int xhci_reset(struct regs *regs) { record('S'); return stop_error; }
static u32 xhci_readl(u32 *reg) { record('R'); return *reg; }
static void xhci_writel(u32 *reg, u32 val) { record('W'); *reg = val; }
static int reset_assert(int *rst) { record('A'); return assert_error; }
static int reset_free(int *rst) { record('F'); return free_error; }
static int reset_release_all(int *rst, int n)
{
    assert(n == 1);
    int err = reset_assert(rst);
    return err ? err : reset_free(rst);
}
static void xhci_cleanup(struct xhci_ctrl *ctrl) { record('C'); }
static int dwc3_shutdown_phy(struct udevice *dev, int *phys)
{
    record('P');
    return phy_error;
}
'''
    harness += function('xhci.c', 'int xhci_stop(')
    harness += function('xhci-apple.c', 'static int apple_xhci_remove(')
    harness += r'''
static void check(int stop, int reset, int phy, int release, int result,
                  const char *events)
{
    struct regs regs = {0};
    struct udevice dev = { .ctrl = { &regs, &regs } };

    memset(trace, 0, sizeof(trace));
    stop_error = stop;
    assert_error = reset;
    phy_error = phy;
    free_error = release;
    assert(apple_xhci_remove(&dev) == result);
    assert(!strcmp(trace, events));
}

int main(void)
{
    check(0, 0, 0, 0, 0, "SRWRWCPAF");
    check(-EBUSY, 0, 0, 0, 0, "SACPF");
    check(-ETIMEDOUT, 0, 0, 0, 0, "SACPF");
    check(-EBUSY, -EIO, 0, 0, -EIO, "SA");
    check(-EBUSY, 0, 0, -EIO, -EIO, "SACPF");
    check(-EBUSY, 0, -EINVAL, -EIO, -EINVAL, "SACPF");
    check(0, -EIO, 0, 0, -EIO, "SRWRWCPA");
    return 0;
}
'''
    source = tmp_path / 'stop.c'
    binary = tmp_path / 'stop'
    source.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
