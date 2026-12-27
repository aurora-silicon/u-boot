# SPDX-License-Identifier: GPL-2.0-or-later
"""Wake a Type-C port controller through both SPMI layouts, on a simulated bus."""
from pathlib import Path
import subprocess


def test_apple_port_controller(tmp_path):
    root = Path(__file__).resolve().parents[3]
    spmi = (root / 'drivers/spmi/spmi-apple.c').read_text()
    hpm = (root / 'drivers/misc/apple_sn201202x.c').read_text()
    header = (root / 'include/apple_sn201202x.h').read_text()

    def cut(src, start, end):
        i = src.index(start)
        return src[i:src.index(end, i)]

    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef unsigned long ulong;
#define __iomem
#define BIT(n) (1U << (n))
#define GENMASK(h, l) ((~0U << (l)) & (~0U >> (31 - (h))))
#define FIELD_PREP(m, v) ((u32)(v) << __builtin_ctz(m))
#define FIELD_GET(m, v) (((v) & (m)) >> __builtin_ctz(m))
struct uthread_mutex { int unused; };
#define uthread_mutex_lock(m) 0
#define uthread_mutex_unlock(m) ((void)0)
struct udevice { struct udevice *parent; void *priv; };
#define dev_get_priv(dev) ((dev)->priv)
#define sn201202x_mark(dev, what) ((void)0)
static ulong now_us;
#define get_timer(base) (now_us / 1000 - (base))
#define udelay(us) ((void)(now_us += (us)))
#define mdelay(ms) udelay((ms) * 1000UL)
static u32 readl(void *addr);
static void writel(u32 val, void *addr);
'''
    harness += cut(spmi, '#define  SPMI_CMD_EXTRA', '/* The uclass')
    harness += ''.join(line + '\n' for line in header.splitlines()
                       if line.startswith('#define APPLE_SN201202X_'))
    harness += cut(hpm, '/* Logical registers */', '/*\n * What became of')
    harness += cut(hpm, 'static int sn201202x_select(',
                   'int apple_sn201202x_host_power_off(')
    harness += r'''
/* The bus: both FIFOs of the controller and one port controller behind it */
static u8 mmio[0x400], regs[128][16], sel, in[16];
static const struct apple_spmi_regs *hw;
static u32 rx[8], cmd;
static int rx_len, rx_pos, in_len, in_pos, ssps;
static bool awake, dead;
static ulong attach_us;

static void reply(u32 val, const u8 *data, int len)
{
    rx_pos = 0;
    rx_len = 1;
    rx[0] = (val & 0x7fff) | BIT(15) | (len ? BIT(len) - 1 : 0) << 16;
    for (int i = 0; i < len; i++) {
        if (!(i % 4))
            rx[rx_len++] = 0;
        rx[rx_len - 1] |= (u32)data[i] << (i % 4 * 8);
    }
}

static u32 readl(void *addr)
{
    long off = (u8 *)addr - mmio;

    if (attach_us && now_us >= attach_us && !regs[TPS_REG_POWER_STATE][0])
        regs[TPS_REG_STATUS][0] = 0xed;
    if (off == hw->status)
        return hw->tx_empty | (rx_pos == rx_len ? hw->rx_empty : 0);
    assert(off == hw->reply && rx_pos < rx_len);
    return rx[rx_pos++];
}

static void writel(u32 val, void *addr)
{
    static const u8 zero[16];
    u8 op = val;

    assert((u8 *)addr - mmio == hw->cmd);
    if (in_pos < in_len) {
        for (int i = 0; i < 4 && in_pos < in_len; i++)
            in[in_pos++] = val >> (i * 8);
        if (in_pos < in_len)
            return;
        memcpy(regs[sel], in, in_len);
        if (sel == TPS_REG_CMD1) {
            assert(!memcmp(in, "SSPS", 4));
            regs[TPS_REG_POWER_STATE][0] = regs[TPS_REG_DATA1][0];
            memset(regs[TPS_REG_CMD1], 0, 4);
            ssps++;
        }
        reply(cmd, NULL, 0);
        return;
    }
    if (dead)
        return;
    assert(rx_pos == rx_len && val & BIT(15) && (val >> 8 & 0x7f) == 0xc);
    if (op == SPMI_OPC_WAKEUP) {
        awake = true;
        reply(val, NULL, 0);
    } else if (op & SPMI_OPC_ZERO_WRITE) {
        sel = op & 0x7f;
        reply(val, NULL, 0);
    } else if ((op & 0xf0) == SPMI_OPC_EXT_READ) {
        if (val >> 16 == TPS_SPMI_SELECT)
            reply(val, &sel, 1);
        else
            reply(val, awake ? regs[sel] : zero, (op & 0xf) + 1);
    } else {
        assert(!(op & 0xf0) && val >> 16 == TPS_SPMI_DATA);
        cmd = val;
        in_len = (op & 0xf) + 1;
        in_pos = 0;
    }
}

/* attach: ms from now until the partner is there, or -1 for an empty port */
static ulong check(const char *mode, u8 state, int attach, int want, int want_ssps)
{
    struct apple_spmi_priv bus_priv = { .base = mmio, .regs = hw };
    struct sn201202x_priv priv = { .sid = 0xc };
    struct udevice bus = { .priv = &bus_priv }, dev = { &bus, &priv };
    ulong start = now_us;

    memset(regs, 0, sizeof(regs));
    memcpy(regs[TPS_REG_MODE], mode, 4);
    regs[TPS_REG_POWER_STATE][0] = state;
    attach_us = attach < 0 ? 0 : now_us + attach * 1000UL + 1;
    rx_pos = rx_len = in_pos = in_len = ssps = 0;
    awake = false;
    assert(apple_sn201202x_host_attach(&dev) == want);
    assert(ssps == want_ssps);
    assert(dead || awake);
    return (now_us - start) / 1000;
}

int main(void)
{
    static const struct apple_spmi_regs *const layouts[] = {
        &apple_spmi_t6041, &apple_spmi_t8142,
    };

    now_us = 9000000;
    hw = layouts[LAYOUT];
    /* Handed over asleep in S0, as on the J575c, with the partner attached */
    assert(check("APP ", 0, 0, APPLE_SN201202X_ATTACHED, 0) < 50);
    /* The partner attaches a little later */
    assert(check("APP ", 0, 200, APPLE_SN201202X_ATTACHED, 0) < 250);
    /* Empty ports share one wait */
    assert(check("APP ", 0, -1, APPLE_SN201202X_EMPTY, 0) <= TPS_ATTACH_MS);
    assert(check("APP ", 0, -1, APPLE_SN201202X_EMPTY, 0) < 50);
    /* Handed over in the boot power state */
    assert(check("APP ", 7, 244, APPLE_SN201202X_ATTACHED, 1) < 300);
    assert(check("APP ", 7, -1, APPLE_SN201202X_EMPTY, 1) >= TPS_ATTACH_MS);
    /* No answer: an error, in bounded time */
    dead = true;
    assert(check("APP ", 0, 0, -ETIMEDOUT, 0) <= TPS_WAKE_MS + 20);
    return 0;
}
'''
    for layout in range(2):
        source = tmp_path / f'hpm{layout}.c'
        binary = tmp_path / f'hpm{layout}'
        source.write_text(harness)
        subprocess.run(['cc', '-Wall', '-Werror', '-Wno-unused-function',
                        '-fsanitize=address,undefined', f'-DLAYOUT={layout}',
                        str(source), '-o', str(binary)], check=True)
        subprocess.run([str(binary)], check=True)
