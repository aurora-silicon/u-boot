# SPDX-License-Identifier: GPL-2.0-or-later
"""Wake Type-C port controllers through both SPMI layouts, on a simulated bus."""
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
static struct udevice hpm[4];
#define device_foreach_child(pos, parent) for (pos = hpm; pos < hpm + 4; pos++)
#define device_is_compatible(dev, name) (!strcmp(name, "apple,sn201202x"))
#define device_probe(dev) 0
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
/* The bus: both FIFOs of the controller and four port controllers behind it */
static const u8 sids[4] = { 0xc, 0xa, 0x8, 0x6 };
static struct port {
    u8 regs[128][16], sel;
    bool awake, dead;
    ulong attach_us;    /* when its partner attaches, 0: never */
} ports[16];
static struct port *cur;
static u8 mmio[0x400], in[16];
static const struct apple_spmi_regs *hw;
static u32 rx[8], cmd;
static int rx_len, rx_pos, in_len, in_pos, ssps;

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
        memcpy(cur->regs[cur->sel], in, in_len);
        if (cur->sel == TPS_REG_CMD1) {
            assert(!memcmp(in, "SSPS", 4));
            cur->regs[TPS_REG_POWER_STATE][0] = cur->regs[TPS_REG_DATA1][0];
            memset(cur->regs[TPS_REG_CMD1], 0, 4);
            ssps++;
        }
        reply(cmd, NULL, 0);
        return;
    }
    assert(rx_pos == rx_len && val & BIT(15));
    cur = &ports[val >> 8 & 0xf];
    if (cur->dead)
        return;
    cur->regs[TPS_REG_STATUS][0] = cur->attach_us && now_us >= cur->attach_us &&
        !cur->regs[TPS_REG_POWER_STATE][0] ? 0xed : 0;
    if (op == SPMI_OPC_WAKEUP) {
        cur->awake = true;
        reply(val, NULL, 0);
    } else if (op & SPMI_OPC_ZERO_WRITE) {
        cur->sel = op & 0x7f;
        reply(val, NULL, 0);
    } else if ((op & 0xf0) == SPMI_OPC_EXT_READ) {
        if (val >> 16 == TPS_SPMI_SELECT)
            reply(val, &cur->sel, 1);
        else
            reply(val, cur->awake ? cur->regs[cur->sel] : zero, (op & 0xf) + 1);
    } else {
        assert(!(op & 0xf0) && val >> 16 == TPS_SPMI_DATA);
        cmd = val;
        in_len = (op & 0xf) + 1;
        in_pos = 0;
    }
}

/* attach: ms from now until the partner is there, or -1 for an empty port */
static void plug(int i, int attach)
{
    ports[sids[i]].attach_us = attach < 0 ? 0 : now_us + attach * 1000UL;
}

static void setup(int i, u8 state, int attach)
{
    struct port *port = &ports[sids[i]];

    memcpy(port->regs[TPS_REG_MODE], "APP ", 4);
    port->regs[TPS_REG_POWER_STATE][0] = state;
    plug(i, attach);
}

/* One start of a port: the result, and how long it took in ms */
static ulong start(int i, int want)
{
    ulong from = now_us;

    assert(apple_sn201202x_host_attach(&hpm[i]) == want);
    /* The PHY starts now: its partner must have settled. */
    if (want == APPLE_SN201202X_ATTACHED)
        assert(now_us - ports[sids[i]].attach_us >= 1000000);
    assert(want < 0 || ports[sids[i]].awake);
    return (now_us - from) / 1000;
}

int main(int argc, char **argv)
{
    static const struct apple_spmi_regs *const layouts[] = {
        &apple_spmi_t6041, &apple_spmi_t8142,
    };
    struct apple_spmi_priv bus_priv = { .base = mmio };
    struct sn201202x_priv priv[4] = {};
    struct udevice bus = { .priv = &bus_priv };
    ulong ms;
    int i;

    now_us = 9000000;
    hw = bus_priv.regs = layouts[argv[1][0] - '0'];
    for (i = 0; i < 4; i++) {
        priv[i].sid = sids[i];
        hpm[i] = (struct udevice){ &bus, &priv[i] };
        setup(i, 0, -1);
    }

    switch (argv[2][0]) {
    case 'b':
        /* Handed over asleep in S0, as on the J575c: two partners settle together */
        plug(0, 0);
        plug(2, 0);
        ms = start(0, APPLE_SN201202X_ATTACHED) + start(1, APPLE_SN201202X_EMPTY) +
             start(2, APPLE_SN201202X_ATTACHED) + start(3, APPLE_SN201202X_EMPTY);
        assert(ms < 1150);
        /* A second start does not wait again */
        ms = start(0, APPLE_SN201202X_ATTACHED) + start(1, APPLE_SN201202X_EMPTY);
        assert(ms < 50);
        /* but for a new partner, also at a port that had one before */
        plug(1, 0);
        assert(start(1, APPLE_SN201202X_ATTACHED) < 1050);
        plug(0, -1);
        assert(start(0, APPLE_SN201202X_EMPTY) < 50);
        plug(0, 0);
        assert(start(0, APPLE_SN201202X_ATTACHED) < 1050);
        assert(!ssps);
        break;
    case 'e':
        /* Empty ports share one short wait */
        for (ms = 0, i = 0; i < 4; i++)
            ms += start(i, APPLE_SN201202X_EMPTY);
        assert(ms < 650);
        break;
    case 'l':
        /* The partner attaches a little later */
        plug(0, 300);
        assert(start(0, APPLE_SN201202X_ATTACHED) < 1400);
        break;
    case 'p':
        /* Handed over in the boot power state */
        setup(0, 7, 300);
        setup(1, 7, -1);
        assert(start(0, APPLE_SN201202X_ATTACHED) < 1400);
        assert(start(1, APPLE_SN201202X_EMPTY) < 550);
        assert(ssps == 2);
        break;
    case 'd':
        /* No answer from any: an error, in bounded time */
        for (i = 0; i < 4; i++)
            ports[sids[i]].dead = true;
        assert(start(0, -ETIMEDOUT) < 2700);
        assert(start(1, -ETIMEDOUT) < 550);
        break;
    default:
        assert(0);
    }
    return 0;
}
'''
    source = tmp_path / 'hpm.c'
    binary = tmp_path / 'hpm'
    source.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', '-Wno-unused-function',
                    '-fsanitize=address,undefined', str(source), '-o', str(binary)],
                   check=True)
    # Each case is a boot of its own, on either SPMI layout
    for layout in '01':
        for case in 'belpd':
            subprocess.run([str(binary), layout, case], check=True, timeout=30)
