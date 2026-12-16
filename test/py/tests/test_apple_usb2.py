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
