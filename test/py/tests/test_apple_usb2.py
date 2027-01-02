# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise Apple's direct-port USB2 reset sequencing with memory-backed registers."""
from pathlib import Path
import subprocess


def usb2_harness():
    """The reset provider's own code, on memory-backed registers."""
    src = (Path(__file__).resolve().parents[3] / 'drivers/phy/phy-apple-atc.c').read_text()

    def function(name):
        start = src.rindex('static ', 0, src.index(name + '('))
        return src[start:src.index('\n}', start) + 2]

    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
typedef uint32_t u32;
typedef unsigned long fdt_size_t;
#define BIT(n) (1U << (n))
#define GENMASK(h, l) ((~0U << (l)) & (~0U >> (31 - (h))))
#define FIELD_PREP(mask, val) ((val) << __builtin_ctz(mask))
#define __iomem
#define udelay(us) ((void)0)
#define mdelay(ms) (assert(t6040), mdelays++)
#define atcphy_apply_tunable(dev, regs, size, name) \
    (assert(t6040 && (size) == 0x4000), apply_tunable(regs, name))
#define dev_err(...) ((void)0)
struct udevice { void *priv; };
struct reset_ctl { struct udevice *dev; };
#define dev_get_priv(dev) ((dev)->priv)
static bool t6040;
static int mdelays;
static int apply_tunable(void *regs, const char *name);
static u32 readl(void *addr);
static void writel(u32 val, void *addr);
'''
    harness += src[src.index('/* Core */'):src.index('/* Apply an "apple,tunable-')]
    for fn in ('atcphy_dwc3_reset_assert', 'atcphy_dwc3_reset_deassert',
               'atcphy_usb2_power_off', 'atcphy_usb2_power_on',
               'atcphy_setup_pipehandler_dummy', 'atcphy_t6040_stop',
               'atcphy_t6040_usb2_runs', 'atcphy_t6040_start',
               'apple_usb2_assert', 'apple_usb2_deassert'):
        harness += function(fn) + '\n'

    return harness + r'''
static u32 pipe_regs[18], usb_regs[8];
#define PIPE(off) pipe_regs[(off) / 4]
#define USB(off) usb_regs[(off) / 4]
static int starts;
'''


def run_c(tmp_path, harness):
    source = tmp_path / 'usb2.c'
    binary = tmp_path / 'usb2'
    source.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_apple_usb2(tmp_path):
    run_c(tmp_path, usb2_harness() + r'''
static int apply_tunable(void *regs, const char *name) { return -ENOENT; }
static u32 readl(void *addr) { return *(u32 *)addr; }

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
''')


def test_apple_usb2_t6040(tmp_path):
    """M4 Pro and Max: Linux t6040-usb2 sequence, and DWC3 stays in reset on any fault."""
    run_c(tmp_path, usb2_harness() + r'''
static u32 evt_regs[9];
#define EVT(off) evt_regs[(off) / 4]
static void *stuck, *gone;
static u32 stuck_bits;
static int tunable_error;
static bool host_tunable, default_seen, evt_status_read;
static u32 sig_init_writes[5];
static int sig_init_count;

static int apply_tunable(void *regs, const char *name)
{
    assert(regs == usb_regs);
    if (tunable_error)
        return tunable_error;
    if (!strcmp(name, "apple,tunable-usb2-default")) {
        /* Five separate SIG writes must precede the tunables when the bank answers. */
        if (!gone) {
            assert(sig_init_count == 5);
            assert(sig_init_writes[0] == USB2PHY_SIG_HOST_2);
            assert(sig_init_writes[1] == USB2PHY_SIG_HOST_1);
            assert(sig_init_writes[2] == USB2PHY_SIG_HOST_0);
            assert(sig_init_writes[3] == USB2PHY_SIG_VBUSDET_FORCE_VAL);
            assert(sig_init_writes[4] == USB2PHY_SIG_VBUSDET_FORCE_EN);
        }
        default_seen = true;
        /* SIG as the J616s has it after this list, see Linux's driver. */
        writel(0x01c0700f, &USB(USB2PHY_SIG));
        return 0;
    }
    assert(!strcmp(name, "apple,tunable-usb2-host"));
    if (!host_tunable)
        return -ENOENT;
    writel((readl(&USB(USB2PHY_SIG)) & ~0x7003U) | 3U, &USB(USB2PHY_SIG));
    return 0;
}

static bool in(void *addr, u32 *bank, size_t size)
{
    return (u32 *)addr >= bank && (u32 *)addr < bank + size;
}

static u32 readl(void *addr)
{
    if (addr == &EVT(USB2EVT_UTMI_CNT))
        evt_status_read = true;
    if (gone && in(addr, gone, gone == pipe_regs ? 18 : gone == usb_regs ? 8 : 9))
        return ~0U;
    return *(u32 *)addr;
}

static void writel(u32 val, void *addr)
{
    u32 cur = *(u32 *)addr;
    if (addr == &USB(USB2PHY_SIG) && !default_seen && sig_init_count < 5)
        sig_init_writes[sig_init_count++] = val & ~cur;
    if (addr == &USB(USB2PHY_USBCTL) && (val & USB2PHY_USBCTL_USB_MODE) == USB2PHY_USBCTL_RUN) {
        assert(evt_status_read);
        if (!gone) {
            assert(!(USB(USB2PHY_SIG) & (USB2PHY_SIG_HOST |
                                         USB2PHY_SIG_VBUSVLDEXT_FORCE_VAL |
                                         USB2PHY_SIG_VBUSVLDEXT_FORCE_EN)));
            assert((USB(USB2PHY_SIG) & (USB2PHY_SIG_VBUSDET_FORCE_VAL |
                                        USB2PHY_SIG_VBUSDET_FORCE_EN)) ==
                   (USB2PHY_SIG_VBUSDET_FORCE_VAL | USB2PHY_SIG_VBUSDET_FORCE_EN));
            assert(PIPE(PIPEHANDLER_NONSELECTED_OVERRIDE) & PIPEHANDLER_DUMMY_PHY_EN);
            assert(PIPE(PIPEHANDLER_MUX_CTRL) ==
                   (FIELD_PREP(PIPEHANDLER_MUX_CTRL_CLK, PIPEHANDLER_MUX_CTRL_CLK_DUMMY) |
                    PIPEHANDLER_MUX_CTRL_DATA_DUMMY));
        }
        assert(!(PIPE(PIPEHANDLER_AON_GEN) & PIPEHANDLER_AON_GEN_DWC3_RESET_N));
    }
    if (gone && in(addr, gone, gone == pipe_regs ? 18 : gone == usb_regs ? 8 : 9))
        return;
    if (addr == stuck)
        val = (val & ~stuck_bits) | (cur & stuck_bits);
    if (addr == &PIPE(PIPEHANDLER_AON_GEN) &&
        !(cur & PIPEHANDLER_AON_GEN_DWC3_RESET_N) &&
        (val & PIPEHANDLER_AON_GEN_DWC3_RESET_N)) {
        assert((USB(USB2PHY_USBCTL) & USB2PHY_USBCTL_USB_MODE) == USB2PHY_USBCTL_RUN);
        assert(EVT(USB2EVT_CTL) & USB2EVT_CTL_EVT_EN);
        starts++;
    }
    *(u32 *)addr = val;
}

static struct apple_atcphy_priv priv = {
    .pipehandler = pipe_regs, .usb2phy = usb_regs, .usb2evt = evt_regs,
    .usb2phy_size = 0x4000,
};
static struct udevice dev = { .priv = &priv };
static struct reset_ctl rst = { .dev = &dev };

/* What Stage 2 leaves: the device role running and DWC3 out of reset. */
static void stage2(void)
{
    memset(pipe_regs, 0, sizeof(pipe_regs));
    memset(usb_regs, 0, sizeof(usb_regs));
    memset(evt_regs, 0, sizeof(evt_regs));
    USB(USB2PHY_SIG) = 0x01c10000;
    USB(USB2PHY_CTL) = 0;
    USB(USB2PHY_MISCTUNE) = 0x008c0813;
    USB(USB2PHY_USBCTL) = USB2PHY_USBCTL_RUN;
    PIPE(PIPEHANDLER_MUX_CTRL) = 0x22;
    PIPE(PIPEHANDLER_AON_GEN) = PIPEHANDLER_AON_GEN_DWC3_RESET_N;
    stuck = gone = NULL;
    starts = tunable_error = mdelays = sig_init_count = 0;
    default_seen = evt_status_read = false;
}

static void fails(void *reg, u32 bits, void *bank)
{
    stage2();
    assert(!apple_usb2_assert(&rst));
    stuck = reg;
    stuck_bits = bits;
    gone = bank;
    sig_init_count = 0;
    default_seen = evt_status_read = false;
    assert(apple_usb2_deassert(&rst) == -EIO);
    assert(!starts);
}

int main(void)
{
    t6040 = true;
    for (int i = 0; i < 4; i++) {
        host_tunable = i & 1;
        stage2();
        for (int again = 0; again < 2; again++) {
            assert(!apple_usb2_assert(&rst));
            assert(PIPE(PIPEHANDLER_AON_GEN) == PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
            assert(USB(USB2PHY_USBCTL) == USB2PHY_USBCTL_ISOLATION);
            /* Repeated assert skips the 5 ms PORT_RESET delay when already set. */
            int before = mdelays;
            assert(!apple_usb2_assert(&rst));
            assert(mdelays == before);
            sig_init_count = 0;
            default_seen = evt_status_read = false;
            USB(USB2PHY_SIG) = 0x01c10000;
            assert(!apple_usb2_deassert(&rst));
            assert(PIPE(PIPEHANDLER_AON_GEN) == PIPEHANDLER_AON_GEN_DWC3_RESET_N);
        }
        assert(starts == 2);
    }

    /* A field that does not take, or a bank that is not there. */
    fails(&USB(USB2PHY_CTL), USB2PHY_CTL_SIDDQ, NULL);
    fails(&USB(USB2PHY_CTL), USB2PHY_CTL_APB_RESET_N, NULL);
    fails(&USB(USB2PHY_USBCTL), USB2PHY_USBCTL_USB_MODE, NULL);
    fails(&USB(USB2PHY_MISCTUNE), USB2PHY_MISCTUNE_REFCLK_GATE_OFF, NULL);
    fails(&EVT(USB2EVT_CTL), USB2EVT_CTL_EVT_EN, NULL);
    fails(NULL, 0, usb_regs);
    fails(NULL, 0, evt_regs);
    fails(NULL, 0, pipe_regs);
    fails(&PIPE(PIPEHANDLER_AON_GEN), PIPEHANDLER_AON_GEN_DWC3_RESET_N, NULL);

    /* USB2EVT_UTMI_CNT reading all ones aborts before USBCTL_RUN and DWC3 release. */
    stage2();
    assert(!apple_usb2_assert(&rst));
    EVT(USB2EVT_UTMI_CNT) = ~0U;
    sig_init_count = 0;
    default_seen = evt_status_read = false;
    USB(USB2PHY_SIG) = 0x01c10000;
    assert(apple_usb2_deassert(&rst) == -EIO);
    assert(!starts);

    /* A DWC3 or USB2 PHY that cannot be stopped returns -EIO. */
    stage2();
    stuck = &PIPE(PIPEHANDLER_AON_GEN);
    stuck_bits = PIPEHANDLER_AON_GEN_DWC3_RESET_N;
    assert(apple_usb2_assert(&rst) == -EIO);

    stage2();
    stuck = &USB(USB2PHY_CTL);
    stuck_bits = USB2PHY_CTL_SIDDQ;
    assert(apple_usb2_assert(&rst) == -EIO);

    stage2();
    gone = usb_regs;
    assert(apple_usb2_assert(&rst) == -EIO);

    stage2();
    assert(!apple_usb2_assert(&rst));
    tunable_error = -EINVAL;
    sig_init_count = 0;
    default_seen = evt_status_read = false;
    USB(USB2PHY_SIG) = 0x01c10000;
    assert(apple_usb2_deassert(&rst) == -EINVAL && !starts);
}
''')


def test_apple_usb2_match(tmp_path):
    """The M3 Ultra's PHY lists the T6040 one too and must stay unbound."""
    src = (Path(__file__).resolve().parents[3] / 'drivers/phy/phy-apple-atc.c').read_text()
    start = src.index('static int apple_usb2_bind(')
    run_c(tmp_path, r'''
#include <assert.h>
#include <errno.h>
#include <string.h>
struct udevice { const char *compat[3]; };
static int device_is_compatible(struct udevice *dev, const char *name)
{
    for (int i = 0; dev->compat[i]; i++)
        if (!strcmp(dev->compat[i], name))
            return 1;
    return 0;
}
''' + src[start:src.index('\n}', start) + 2] + r'''
int main(void)
{
    struct udevice ultra = { { "apple,t6032-atcphy", "apple,t6040-atcphy" } };
    struct udevice pro = { { "apple,t6040-atcphy" } };
    struct udevice air = { { "apple,t8132-atcphy" } };

    assert(apple_usb2_bind(&ultra) == -ENODEV);
    assert(!apple_usb2_bind(&pro) && !apple_usb2_bind(&air));
}
''')


def test_apple_atcphy_direct_usb2(tmp_path):
    """Exercise stopped-PHY USB2 host latch on T8103/T8112/T6000/T8122 ports."""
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
               'atcphy_setup_pipehandler_dummy', 'apple_atcphy_rst_assert',
               'apple_atcphy_rst_deassert'):
        harness += function(fn) + '\n'

    harness += r'''
static u32 pipe_regs[18], usb_regs[8];
#define PIPE(off) pipe_regs[(off) / 4]
#define USB(off) usb_regs[(off) / 4]
static int starts;

static void writel(u32 val, void *addr)
{
    /* T8103/T8112/T6000/T8122 must never touch T8132-only PIPEHANDLER_USB2_CONFIG. */
    assert(addr != &PIPE(PIPEHANDLER_USB2_CONFIG));
    if (addr == &USB(USB2PHY_SIG)) {
        assert(USB(USB2PHY_USBCTL) == USB2PHY_USBCTL_ISOLATION);
        assert(!(PIPE(PIPEHANDLER_AON_GEN) & PIPEHANDLER_AON_GEN_DWC3_RESET_N));
    }
    if (addr == &USB(USB2PHY_USBCTL) && val == USB2PHY_USBCTL_RUN) {
        assert((USB(USB2PHY_SIG) & USB2PHY_SIG_HOST) == USB2PHY_SIG_HOST);
        assert(!(USB(USB2PHY_SIG) & USB2PHY_SIG_HOST_T8132));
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
    struct apple_atcphy_priv priv = {
        .direct_usb2 = true,
        .pipehandler = pipe_regs,
        .usb2phy = usb_regs,
    };
    struct udevice dev = { .priv = &priv };
    struct reset_ctl rst = { .dev = &dev };

    /* Simulate Stage 2 (aura/m1n1) device-mode state: USB2PHY_SIG_HOST clear, PHY running. */
    USB(USB2PHY_SIG) = 0x01c1000fU;
    USB(USB2PHY_USBCTL) = USB2PHY_USBCTL_RUN;
    PIPE(PIPEHANDLER_AON_GEN) = PIPEHANDLER_AON_GEN_DWC3_RESET_N;

    for (int i = 0; i < 2; i++) {
        assert(!apple_atcphy_rst_deassert(&rst));
        assert((USB(USB2PHY_SIG) & USB2PHY_SIG_HOST) == USB2PHY_SIG_HOST);
        assert(PIPE(PIPEHANDLER_AON_GEN) == PIPEHANDLER_AON_GEN_DWC3_RESET_N);
        assert(USB(USB2PHY_USBCTL) == USB2PHY_USBCTL_RUN);

        assert(!apple_atcphy_rst_assert(&rst));
        assert(PIPE(PIPEHANDLER_AON_GEN) == PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
        assert(USB(USB2PHY_USBCTL) == USB2PHY_USBCTL_ISOLATION);
    }
    assert(starts == 2);

    /* Non-direct/unmapped PHY remains a safe no-op. */
    priv.direct_usb2 = false;
    assert(!apple_atcphy_rst_deassert(&rst));
    assert(!apple_atcphy_rst_assert(&rst));
    assert(starts == 2);
}
'''
    source = tmp_path / 'direct_usb2.c'
    binary = tmp_path / 'direct_usb2'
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
    int num_iommus;
    bool bypass, t6040;
};
struct ofnode_phandle_args { struct udevice *node; };
static struct udevice dart0, dart1;
static int num_streams;
#define dev_count_phandle_with_args(...) num_streams
#define dev_err(...) ((void)0)
#define device_is_compatible(dev, name) ((dev)->t6040)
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
    host.num_iommus = 2;
    for (int mask = 0; mask < 4; mask++) {
        dart0.bypass = mask & 1;
        dart1.bypass = mask & 2;
        assert(apple_xhci_check_dma(&host) == (mask == 3 ? 0 : -EOPNOTSUPP));
    }
    /* T6040: translating DARTs do, when the DMA layer maps through both. */
    dart0.bypass = dart1.bypass = false;
    host.t6040 = true;
    host.num_iommus = 1;
    assert(apple_xhci_check_dma(&host) == -EOPNOTSUPP);
    host.num_iommus = 2;
    assert(!apple_xhci_check_dma(&host));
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
    """Check ring cleanup after a failed probe, normal stop or forced reset."""
    host = Path(__file__).resolve().parents[3] / 'drivers/usb/host'

    def function(file, signature):
        src = (host / file).read_text()
        start = src.index(signature)
        return src[start:src.index('\n}', start) + 2] + '\n'

    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
typedef unsigned int u32;
struct regs { u32 or_usbsts, irq_pending; };
struct xhci_ctrl { struct regs *hcor, *ir_set; void *dcbaa; };
struct apple_xhci_plat { int reset, phys; };
struct udevice { struct apple_xhci_plat plat; struct xhci_ctrl ctrl; };
#define dev_get_plat(dev) (&(dev)->plat)
#define dev_get_priv(dev) (&(dev)->ctrl)
#define dev_warn(...) ((void)0)
#define dev_err(...) ((void)0)
#define debug(...) ((void)0)
#define STS_EINT 8
#define ER_IRQ_DISABLE(val) ((val) & ~2U)
static int stop_error, assert_error, phy_error, free_error;
static char trace[32];
static void record(char event) { trace[strlen(trace)] = event; }
static int xhci_reset(struct regs *regs)
{
    assert(regs);
    record('S');
    return stop_error;
}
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
static void xhci_cleanup(struct xhci_ctrl *ctrl)
{
    record('C');
    memset(ctrl, 0, sizeof(*ctrl));
}
static int dwc3_shutdown_phy(struct udevice *dev, int *phys)
{
    record('P');
    return phy_error;
}

/* Reach xhci_register with a valid capability length and an active PHY. */
typedef size_t fdt_size_t;
struct xhci_hccr { u32 cr_capbase; };
struct xhci_hcor;
struct dwc3 { u32 g_txfifosiz; };
static struct xhci_hccr caps = { sizeof(caps) };
static int recovery_error;
static bool rings_mapped;
#define apple_xhci_check_port(dev) 0
#define apple_xhci_check_dma(dev) 0
#define apple_xhci_wake_port(dev) record('H')
#define dev_read_addr_size_name_ptr(dev, name, size) (*(size) = sizeof(caps), &caps)
#define IS_ALIGNED(addr, align) (!((addr) % (align)))
#define reset_get_by_index(dev, i, rst) 0
#define reset_deassert(rst) 0
#define dwc3_setup_phy(dev, phys) 0
#define DWC3_REG_OFFSET 0
#define dwc3_core_init(core) 0
#define dwc3_set_mode(core, mode) ((void)(core))
#define HC_LENGTH(val) (val)
static int xhci_register(struct udevice *dev, struct xhci_hccr *caps,
                         struct xhci_hcor *op)
{
    record('X');
    if (rings_mapped)
        dev->ctrl.dcbaa = caps;
    assert_error = recovery_error;
    return -ENODEV;
}
'''
    harness += function('xhci.c', 'int xhci_stop(')
    harness += function('xhci-apple.c', 'static int apple_xhci_probe(')
    harness += function('xhci-apple.c', 'static int apple_xhci_remove(')
    harness += r'''
static void failed_probe(bool mapped, int reset, const char *events)
{
    struct udevice dev = {0};

    memset(trace, 0, sizeof(trace));
    assert_error = 0;
    recovery_error = reset;
    rings_mapped = mapped;
    assert(apple_xhci_probe(&dev) == -ENODEV);
    assert(!strcmp(trace, events));
    assert(dev.ctrl.dcbaa == (mapped && reset ? &caps : NULL));
}

/* As dm_remove_devices_active(): a device that failed to remove is removed again. */
static void check(int stop, int reset, int phy, int release, const char *events)
{
    struct regs regs = {0};
    struct udevice dev = { .ctrl = { &regs, &regs } };

    memset(trace, 0, sizeof(trace));
    stop_error = stop;
    assert_error = reset;
    phy_error = phy;
    free_error = release;
    for (int pass = 0; pass < 2; pass++)
        if (!apple_xhci_remove(&dev))
            break;
    assert(!strcmp(trace, events));
}

int main(void)
{
    /* Wake the port controller, assert reset, read caps, fail registration, stop PHY and assert
     * reset again. Only reclaim live rings if that second reset worked.
     */
    failed_probe(true, 0, "HARXPACF");
    failed_probe(true, -EIO, "HARXPAF");
    failed_probe(false, 0, "HARXPAF");
    failed_probe(false, -EIO, "HARXPAF");
    check(0, 0, 0, 0, "SRWRWCPAF");
    check(-EBUSY, 0, 0, 0, "SACPF");
    check(-ETIMEDOUT, 0, 0, 0, "SACPF");
    /* Whatever fails, one pass is all: the next would find no rings. */
    check(-EBUSY, -EIO, 0, 0, "SAF");
    check(-EBUSY, 0, 0, -EIO, "SACPF");
    check(-EBUSY, 0, -EINVAL, -EIO, "SACPF");
    check(0, -EIO, 0, 0, "SRWRWCPA");
    return 0;
}
'''
    source = tmp_path / 'stop.c'
    binary = tmp_path / 'stop'
    source.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_apple_usb2_scratchpads(tmp_path):
    """DMA unmap must match allocation even when DWC3 is held in reset."""
    root = Path(__file__).resolve().parents[3]
    header = (root / 'include/usb/xhci.h').read_text()
    source = (root / 'drivers/usb/host/xhci-mem.c').read_text()

    def extract(src, start, end):
        i = src.index(start)
        return src[i:src.index(end, i) + len(end)] + '\n'

    harness = r'''
#include <assert.h>
#include <errno.h>
#include <malloc.h>
#include <stdint.h>
#include <string.h>
typedef uint64_t u64;
typedef uint32_t u32;
#define cpu_to_le64(x) __builtin_bswap64(x)
#define le64_to_cpu(x) __builtin_bswap64(x)
#define BUG_ON(cond) assert(!(cond))
#define xhci_flush_cache(addr, size) ((void)0)
#define xhci_malloc malloc
#define iommu_dma_mapping_error(addr) (!(addr))
'''
    harness += extract(header, '#define HCS_MAX_SCRATCHPAD(', '\n')
    harness += extract(header, 'struct xhci_scratchpad {', '};')
    harness += r'''
struct xhci_hccr { uint32_t cr_hcsparams2; };
struct xhci_hcor { uint32_t or_pagesize; };
struct dcbaa { u64 dev_context_ptrs[1]; };
struct xhci_ctrl {
    struct xhci_hccr *hccr;
    struct xhci_hcor *hcor;
    struct xhci_scratchpad *scratchpad;
    struct dcbaa *dcbaa;
    int page_size;
};
static unsigned int maps, fail_at, in_reset;
static size_t sizes[2];
static uint32_t xhci_readl(uint32_t *reg)
{
    assert(!in_reset);
    return *reg;
}
static u64 xhci_dma_map(struct xhci_ctrl *ctrl, void *ptr, size_t size)
{
    assert(ptr && size && maps < 2);
    if (maps + 1 == fail_at)
        return 0;
    sizes[maps++] = size;
    return 0x100000ULL * maps;
}
static void xhci_dma_unmap(struct xhci_ctrl *ctrl, u64 addr, size_t size)
{
    assert(maps && addr == 0x100000ULL * maps);
    assert(size == sizes[--maps]);
}
'''
    harness += extract(source, 'static int xhci_scratchpad_alloc(', '\n}')
    harness += extract(source, 'static void xhci_scratchpad_free(', '\n}')
    harness += r'''
static void check(unsigned int count, unsigned int fail)
{
    struct xhci_hccr cap = { ((count & 31) << 27) | ((count & 0x3e0) << 16) };
    struct xhci_hcor op = { 4 };
    struct dcbaa base = {0};
    struct xhci_ctrl ctrl = { .hccr = &cap, .hcor = &op, .dcbaa = &base };

    fail_at = fail;
    in_reset = 0;
    assert(xhci_scratchpad_alloc(&ctrl) == (fail ? -ENOMEM : 0));
    assert(maps == (count && !fail ? 2 : 0));
    in_reset = 1;
    xhci_scratchpad_free(&ctrl);
    assert(!maps && !ctrl.scratchpad && !base.dev_context_ptrs[0]);
}

int main(void)
{
    check(0, 0);
    check(1, 0);
    check(33, 0);
    check(2, 1);
    check(2, 2);
    return 0;
}
'''
    cfile = tmp_path / 'scratchpad.c'
    binary = tmp_path / 'scratchpad'
    cfile.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', str(cfile), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_apple_t6050_combo_usb2(tmp_path):
    """Exercise T6050 combo PHY dummy PIPE, USB2 host start/stop, and port reset."""
    src = (Path(__file__).resolve().parents[3] / 'drivers/phy/phy-apple-atc.c').read_text()

    def function(name):
        start = src.rindex('static ', 0, src.index(name + '('))
        return src[start:src.index('\n}', start) + 2]

    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
typedef uint32_t u32;
typedef unsigned long fdt_size_t;
#define BIT(n) (1U << (n))
#define GENMASK(h, l) ((~0U << (l)) & (~0U >> (31 - (h))))
#define FIELD_PREP(mask, val) ((val) << __builtin_ctz(mask))
#define PHY_TYPE_USB2 4
#define PHY_TYPE_USB3 5
#define __iomem
#define udelay(us) ((void)0)
#define dev_err(...) ((void)0)
struct power_domain { int dummy; };
struct udevice { struct udevice *parent; void *priv; };
struct reset_ctl { struct udevice *dev; };
struct phy { struct udevice *dev; unsigned long id; };
#define dev_get_priv(dev) ((dev)->priv)
#define dev_get_parent(dev) ((dev)->parent)
#define readl(addr) (*(u32 *)(addr))
#define writel(val, addr) (*(u32 *)(addr) = (val))
static int atcphy_apply_tunable(struct udevice *dev, void *regs, fdt_size_t size, const char *name)
{
    (void)dev; (void)regs; (void)size; (void)name;
    return -ENOENT;
}
'''
    harness += src[src.index('/* Core */'):src.index('/* Apply an "apple,tunable-')]
    t6050_defs = src[src.index('#define PIPEHANDLER_MUX_CTRL_T6050_CLK'):
                     src.index('static void apple_t6050_combo_usb2_stop(')]
    harness += t6050_defs
    for fn in ('apple_t6050_combo_usb2_stop', 'apple_t6050_combo_pipe_cold_dummy',
               'apple_t6050_combo_usb2_start', 'apple_t6050_combo_usb2_reset',
               'apple_t6050_combo_assert', 'apple_t6050_combo_deassert'):
        harness += function(fn) + '\n'

    harness += r'''
static u32 pipe_regs[16], usb2_regs[8], usb2_dig_regs[4];
#define PIPE(off) pipe_regs[(off) / 4]
#define USB2(off) usb2_regs[(off) / 4]
#define DIG(off) usb2_dig_regs[(off) / 4]

int main(void)
{
    struct apple_t6050_combo_priv priv = {
        .usb2phy = usb2_regs,
        .usb2phy_size = sizeof(usb2_regs),
        .usb2_digital = usb2_dig_regs,
        .pipehandler = pipe_regs,
    };
    struct udevice rdev = { .priv = &priv };
    struct udevice pdev = { .parent = &rdev };
    struct reset_ctl rst = { .dev = &rdev };
    struct phy phy_u2 = { .dev = &pdev, .id = PHY_TYPE_USB2 };
    struct phy phy_u3 = { .dev = &pdev, .id = PHY_TYPE_USB3 };

    /* Live non-dummy PIPE producer (e.g. native USB3 0x10) must be refused. */
    PIPE(PIPEHANDLER_MUX_CTRL) = 0x10;
    assert(apple_t6050_combo_deassert(&rst) == -EBUSY);
    assert(!priv.usb2_active);

    /* Cold uninitialized state (mux=0): parks on 0x42, starts USB2, releases reset. */
    PIPE(PIPEHANDLER_MUX_CTRL) = 0;
    USB2(USB2PHY_CTL) = USB2PHY_CTL_SIDDQ | USB2PHY_CTL_RESET | USB2PHY_CTL_PORT_RESET;
    USB2(USB2PHY_MISCTUNE) = USB2PHY_MISCTUNE_APBCLK_GATE_OFF | USB2PHY_MISCTUNE_REFCLK_GATE_OFF;
    assert(apple_t6050_combo_deassert(&rst) == 0);
    assert(priv.usb2_active);
    assert((PIPE(PIPEHANDLER_MUX_CTRL) & PIPEHANDLER_MUX_CTRL_T6050_MASK) ==
           PIPEHANDLER_MUX_CTRL_T6050_DUMMY);
    assert(PIPE(PIPEHANDLER_NONSELECTED_OVERRIDE) & PIPEHANDLER_DUMMY_PHY_EN);
    assert(PIPE(PIPEHANDLER_AON_GEN) == PIPEHANDLER_AON_GEN_DWC3_RESET_N);
    assert((USB2(USB2PHY_USBCTL) & USB2PHY_USBCTL_USB_MODE) == USB2PHY_USBCTL_RUN);
    assert(USB2(USB2PHY_SIG) & USB2PHY_SIG_HOST);
    assert((DIG(USB2EVT_CTL) & (USB2EVT_CTL_LOAD_CNT | USB2EVT_CTL_EVT_EN)) ==
           (USB2EVT_CTL_LOAD_CNT | USB2EVT_CTL_EVT_EN));

    /* Port reset pulses PORT_RESET and leaves it cleared; USB3 is a no-op. */
    assert(apple_t6050_combo_usb2_reset(&phy_u3) == 0);
    assert(apple_t6050_combo_usb2_reset(&phy_u2) == 0);
    assert(!(USB2(USB2PHY_CTL) & USB2PHY_CTL_PORT_RESET));

    /* Assert puts DWC3 in reset and isolates/stops USB2 cleanly. */
    assert(apple_t6050_combo_assert(&rst) == 0);
    assert(!priv.usb2_active);
    assert(PIPE(PIPEHANDLER_AON_GEN) == PIPEHANDLER_AON_GEN_DWC3_FORCE_CLAMP_EN);
    assert((USB2(USB2PHY_USBCTL) & USB2PHY_USBCTL_USB_MODE) == USB2PHY_USBCTL_ISOLATION);
    assert(USB2(USB2PHY_CTL) & (USB2PHY_CTL_SIDDQ | USB2PHY_CTL_RESET | USB2PHY_CTL_PORT_RESET));
    assert(USB2(USB2PHY_MISCTUNE) &
           (USB2PHY_MISCTUNE_APBCLK_GATE_OFF | USB2PHY_MISCTUNE_REFCLK_GATE_OFF));

    /* Second cycle works from parked dummy state 0x42. */
    assert(apple_t6050_combo_deassert(&rst) == 0);
    assert(priv.usb2_active);
    assert(apple_t6050_combo_assert(&rst) == 0);
    return 0;
}
'''
    cfile = tmp_path / 't6050-combo-usb2.c'
    binary = tmp_path / 't6050-combo-usb2'
    cfile.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', str(cfile), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
