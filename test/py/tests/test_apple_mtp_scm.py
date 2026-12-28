# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Run drivers/input/apple_mtp_scm.c against a simulated MTP and real libfdt."""
from pathlib import Path
import re
import subprocess

HEAD = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <libfdt.h>

typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32; typedef uint64_t u64;
typedef uint16_t __le16; typedef uint32_t __le32;
typedef unsigned long ulong;
typedef uint64_t phys_addr_t, fdt_addr_t, fdt_size_t;
typedef int ofnode;
#define __packed __attribute__((packed))
#define BIT(n) (1UL << (n))
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define ALIGN(x, a) (((x) + (a) - 1) & ~((typeof(x))(a) - 1))
#define min(a, b) ((a) < (b) ? (a) : (b))
#define SZ_4K 0x1000
#define SZ_16K 0x4000
#define SZ_64K 0x10000
#define SZ_2M 0x200000
#define SZ_8M 0x800000
#define cpu_to_le16(x) (x)
#define cpu_to_le32(x) (x)
#define le16_to_cpu(x) (x)
#define FDT_ADDR_T_NONE ((fdt_addr_t)-1)
#define dsb() ((void)0)
static u32 get_unaligned_le32(const void *p) { u32 v; memcpy(&v, p, 4); return v; }

struct udevice { void *priv, *uclass; const void *driver; bool active; };
struct ofnode_phandle_args { ofnode node; int args_count; u32 args[1]; };
struct mbox_chan { int unused; };
struct input_config { struct udevice *dev; int (*read_keys)(struct input_config *); };
struct stdio_dev { char name[16]; };
struct keyboard_priv { struct stdio_dev sdev; struct input_config input; };
struct keyboard_ops { int unused; };
struct udevice_id { const char *compatible; };
struct driver { const char *name; int id; const struct udevice_id *of_match;
    int (*probe)(struct udevice *); int (*remove)(struct udevice *);
    int priv_auto; const struct keyboard_ops *ops; int flags; };
#define U_BOOT_DRIVER(n) static const struct driver drv_##n
#define DM_DRIVER_GET(n) (&drv_##n)
enum { UCLASS_KEYBOARD, UCLASS_IOMMU };
#define DM_FLAG_OS_PREPARE 1
#define DM_FLAG_LEAVE_PD_ON 2
#define LMB_MEM_ALLOC_MAX 1
#define LMB_NOOVERWRITE 1
enum { DCACHE_WRITETHROUGH, DCACHE_WRITEBACK };
#define APPLE_DART_RETAINED_TABLES 0x8000
#define APPLE_RTKIT_PWR_STATE_QUIESCED 0x10
struct apple_rtkit_buffer { void *buffer; u64 dva; size_t size; bool is_mapped; int endpoint; };
struct apple_rtkit { void *cookie; int (*setup)(void *, struct apple_rtkit_buffer *);
    void (*rx)(void *, u64); struct apple_rtkit_buffer bufs[4]; int nbufs; };
typedef void (*apple_rtkit_app_rx)(void *, u64);
struct apple_kbd_priv { int unused; };

static struct udevice dev, dart;
static void *dev_get_priv(struct udevice *d) { return d->priv; }
static void *dev_get_uclass_priv(struct udevice *d) { return d->uclass; }
static bool device_active(struct udevice *d) { return d->active; }

/* Time moves on by itself, so every wait ends. */
static ulong now;
static ulong get_timer(ulong base) { return now++ / 4 - base; }

/* ---- the MTP ---- */
static u8 *ram;             /* two zones, 8 MiB aligned */
static u32 asc[64];
static u64 window[2];
static int allocs, frees, uncached, mapped, shutdowns, session_frees, map_error, boot_error;
static bool silent, crash;
static u64 rings[3];        /* immediate, opportunistic, transmit */
static u64 queue[64];
static unsigned int queued, taken;
static u32 tx_pos;
static int started, idle, enables, enable_at_frames, frames_sent;
static u8 keys[16][12];
static int nkeys;
static struct apple_rtkit session;

static u32 readl(const volatile void *p) { return *(const volatile u32 *)p; }
static void writel(u32 v, volatile void *p) { *(volatile u32 *)p = v; }
static void writeb(u8 v, volatile void *p) { *(volatile u8 *)p = v; }

static void fw_post(u64 msg) { assert(queued < ARRAY_SIZE(queue)); queue[queued++] = msg; }

/* Send a frame through a ring the way the firmware does, wrapping byte by byte. */
static void fw_send(int ring, u8 channel, u8 iface, u8 flags, const void *data, u32 len)
{
    u32 cap = (ring ? SZ_4K : SZ_2M) - 8, ts = channel == 0x14 ? 8 : 0;
    u32 body = ALIGN(8 + ts + len, 4), sum = 0;
    u8 f[600] = { 8, channel, body, body >> 8, 0, iface, 0, 0, flags, 0, len, len >> 8 };
    u32 *idx = (u32 *)(uintptr_t)rings[ring];
    u32 pos = idx[0];

    assert(body + 12 <= sizeof(f));
    memcpy(f + 16 + ts, data, len);
    for (u32 i = 0; i < 8 + body; i += 4)
        sum += get_unaligned_le32(f + i);
    sum = 0xffffffff - sum;
    memcpy(f + 8 + body, &sum, 4);
    for (u32 i = 0; i < body + 12; i++, pos = (pos + 1) % cap)
        ((u8 *)(idx + 2))[pos] = f[i];
    idx[0] = pos;
    frames_sent++;
    fw_post(1 + ring);
}

static void fw_announce(u8 iface, const char *name, u8 more)
{
    u8 init[22] = { 0xf0, 0, 0, iface };

    strncpy((char *)init + 4, name, 16);
    init[20] = more;
    fw_send(0, 0x12, 0, 0, init, sizeof(init));
}

static void fw_ready(u8 iface) { fw_send(0, 0x12, 0, 0, (u8[]){ 0xf1, iface }, 2); }

/* The host rang the transmit doorbell: check the frame as the firmware would. */
static void fw_transmit(void)
{
    u32 *idx = (u32 *)(uintptr_t)rings[2], cap = SZ_2M - 8, sum = 0;
    u8 f[28];

    assert((idx[0] + cap - tx_pos) % cap == sizeof(f));
    for (u32 i = 0; i < sizeof(f); i++)
        f[i] = ((u8 *)(idx + 2))[(tx_pos + i) % cap];
    for (u32 i = 0; i < sizeof(f); i += 4)
        sum += get_unaligned_le32(f + i);
    assert(sum == 0xffffffff);
    assert(f[0] == 8 && f[1] == 0x11 && f[2] == 16 && !f[5] && f[8] == 0x80 && f[10] == 2);
    assert(f[16] == 0xb4 && f[17] == 2);
    tx_pos = idx[1] = idx[0];
    enables++;
    enable_at_frames = frames_sent;
    fw_ready(2);
}

static struct apple_rtkit *apple_rtkit_init(struct mbox_chan *c, void *cookie, void *setup, void *destroy)
{
    (void)c; (void)destroy;
    memset(&session, 0, sizeof(session));
    session.cookie = cookie;
    session.setup = setup;
    return &session;
}
static void apple_rtkit_set_app(struct apple_rtkit *r, int ep, apple_rtkit_app_rx rx)
{
    assert(ep == 0x20);
    r->rx = rx;
}
static int apple_rtkit_boot(struct apple_rtkit *r)
{
    static const struct apple_rtkit_buffer want[] = {
        { .size = 0x4000, .endpoint = 1 }, { .size = 0x5000, .endpoint = 2 },
        { .size = 0x1000, .endpoint = 4, .is_mapped = true, .dva = 0x314c10000 },
        { .size = 0x8000, .endpoint = 8 },
    };

    assert(asc[0x44 / 4] == 0x10 && mapped && uncached && r->rx);
    if (boot_error)
        return boot_error;
    for (unsigned int i = 0; i < ARRAY_SIZE(want); i++) {
        r->bufs[i] = want[i];
        assert(!r->setup(r->cookie, &r->bufs[i]));
        assert(r->bufs[i].is_mapped || !(r->bufs[i].dva & (SZ_16K - 1)));
        r->nbufs++;
    }
    struct apple_rtkit_buffer bad = { .size = 0x1000, .is_mapped = true, .dva = 0x314bff000 };
    assert(r->setup(r->cookie, &bad) == -EFAULT);
    bad.dva = 0x314d40000;
    assert(r->setup(r->cookie, &bad) == -EFAULT);
    bad = (struct apple_rtkit_buffer){ .size = SZ_8M };
    assert(r->setup(r->cookie, &bad) == -ENOMEM);
    return 0;
}
static int apple_rtkit_start_app(struct apple_rtkit *r) { (void)r; return 0; }
static int apple_rtkit_send_app(struct apple_rtkit *r, u64 msg)
{
    (void)r;
    switch (msg & 0xfff) {
    case 0xa0: rings[0] = msg & ~0xfffULL; break;
    case 0xa1: rings[1] = msg & ~0xfffULL; break;
    case 0xb0: rings[2] = msg & ~0xfffULL; break;
    case 0xfd:
        assert(rings[0] && rings[1] && rings[2]);
        if (!silent)
            fw_post(0xfe);
        break;
    case 0xff:
        started++;
        fw_announce(6, "mtp", 0);
        fw_announce(2, "keyboard", 1);
        fw_announce(2, "keyboard", 0);
        fw_ready(6);
        break;
    case 0x02: fw_transmit(); break;
    default: assert(0);
    }
    return 0;
}
static int apple_rtkit_poll(struct apple_rtkit *r, ulong timeout)
{
    (void)timeout;
    if (crash)
        return -EINVAL;
    /* The last interface comes some checks after the keyboard. */
    if (taken == queued && started && ++idle == 5)
        fw_announce(1, "multi-touch", 0);
    if (taken == queued) {
        taken = queued = 0;
        now += timeout / 250;
        return -ETIMEDOUT;
    }
    r->rx(r->cookie, queue[taken++]);
    return 0;
}
static int apple_rtkit_get_buffers(struct apple_rtkit *r, struct apple_rtkit_buffer *b, size_t n)
{
    assert(n >= (size_t)r->nbufs);
    memcpy(b, r->bufs, r->nbufs * sizeof(*b));
    return r->nbufs;
}
static int apple_rtkit_shutdown(struct apple_rtkit *r, int state)
{
    assert(r == &session && state == APPLE_RTKIT_PWR_STATE_QUIESCED);
    shutdowns++;
    return 0;
}
static void apple_rtkit_free(struct apple_rtkit *r) { assert(r == &session); session_frees++; }

/* ---- the rest of U-Boot ---- */
static int apple_kbd_handle_report(struct input_config *in, struct apple_kbd_priv *p, void *d, size_t n)
{
    (void)in; (void)p;
    assert(n <= sizeof(keys[0]) && nkeys < 16);
    memcpy(keys[nkeys++], d, n);
    return 1;
}
static int apple_dart_retained_map(struct udevice *d, u32 sid, phys_addr_t pa, size_t size, void *tables)
{
    assert(d == &dart && sid == 4 && size == 0x600000 && (u8 *)tables + 0x200000 == (u8 *)pa);
    if (map_error)
        return map_error;
    mapped++;
    return 0;
}
static void apple_dart_retained_unmap(struct udevice *d, u32 sid, phys_addr_t pa, void *tables)
{
    /* The firmware must be off by now. */
    assert(d == &dart && sid == 4 && pa && tables && !asc[0x44 / 4]);
    mapped--;
}
static int lmb_alloc_mem(int type, u64 align, phys_addr_t *addr, u64 size, u32 flags)
{
    (void)type; (void)flags;
    assert(align == SZ_8M && size == SZ_8M && *addr == window[0] + window[1] - 1);
    *addr = (phys_addr_t)ram;
    allocs++;
    return 0;
}
static long lmb_free(phys_addr_t a, u64 s, u32 f)
{
    (void)f;
    assert(a == (phys_addr_t)ram && s == SZ_8M);
    frees++;
    return 0;
}
static void flush_dcache_range(ulong a, ulong b) { assert(b - a == SZ_8M && !uncached); }
static void mmu_set_region_dcache_behaviour(phys_addr_t a, size_t s, int option)
{
    assert(a == (phys_addr_t)ram && s == SZ_8M);
    uncached = option == DCACHE_WRITETHROUGH;
}
static void *dev_read_addr_name(struct udevice *d, const char *n)
{
    (void)d; assert(!strcmp(n, "asc")); return asc;
}
static fdt_addr_t dev_read_addr_size_name(struct udevice *d, const char *n, fdt_size_t *s)
{
    (void)d; assert(!strcmp(n, "sram")); *s = 0x140000; return 0x314c00000;
}
static int dev_read_phandle_with_args(struct udevice *d, const char *l, const char *c, int n, int i,
                                      struct ofnode_phandle_args *a)
{
    (void)d; (void)l; (void)c; (void)n; (void)i;
    *a = (struct ofnode_phandle_args){ 9, 1, { 4 } };
    return 0;
}
static ofnode dev_ofnode(struct udevice *d) { (void)d; return 1; }
static int ofnode_read_u64_array(ofnode n, const char *p, u64 *out, size_t count)
{
    (void)n; assert(!strcmp(p, "apple,dma-range") && count == 2);
    memcpy(out, window, sizeof(window));
    return 0;
}
static int ofnode_get_path(ofnode n, char *buf, int len)
{
    (void)n; snprintf(buf, len, "/soc/input@314600000"); return 0;
}
#define ofnode_for_each_compatible_node(n, c) for (n = 1; n; n = 0)
static bool ofnode_is_enabled(ofnode n) { return n == 1; }
static ofnode ofnode_find_subnode(ofnode n, const char *s) { return n && !strcmp(s, "keyboard"); }
static bool ofnode_valid(ofnode n) { return n; }
static ofnode ofnode_null(void) { return 0; }
static int mbox_get_by_index(struct udevice *d, int i, struct mbox_chan *c) { (void)d; (void)i; (void)c; return 0; }
static void input_add_tables(struct input_config *i, bool g) { (void)i; (void)g; }
static int input_stdio_register(struct stdio_dev *s) { assert(!strcmp(s->name, "mtpkbd")); return 0; }
static int probe(void);
static int uclass_get_device_by_ofnode(int id, ofnode n, struct udevice **out)
{
    (void)n;
    if (id == UCLASS_IOMMU) {
        *out = &dart;
        return 0;
    }
    *out = &dev;
    return dev.active ? 0 : probe();
}
static int uclass_find_device_by_ofnode(int id, ofnode n, struct udevice **out)
{
    (void)id; (void)n; *out = &dev; return 0;
}
'''

TAIL = r'''
static struct keyboard_priv kp;
static struct apple_mtp_scm_priv *pr;

static int probe(void)
{
    int ret;

    free(dev.priv);
    dev.priv = pr = calloc(1, sizeof(*pr));
    dev.uclass = &kp;
    dev.driver = &drv_apple_mtp_scm;
    ret = apple_mtp_scm_probe(&dev);
    dev.active = !ret;
    return ret;
}

static void reset(void)
{
    memset(ram, 0xaa, SZ_8M);
    memset(asc, 0, sizeof(asc));
    memset(rings, 0, sizeof(rings));
    allocs = frees = uncached = mapped = shutdowns = session_frees = map_error = boot_error = 0;
    silent = crash = dev.active = apple_mtp_scm_booted = false;
    queued = taken = tx_pos = started = idle = enables = frames_sent = nkeys = 0;
}

static int check(void) { return kp.input.read_keys(&kp.input); }

static void *new_fdt(void)
{
    static u8 blob[0x4000];
    int resv, soc, node;

    assert(!fdt_create_empty_tree(blob, sizeof(blob)));
    assert(!fdt_setprop_u32(blob, 0, "#address-cells", 2));
    assert(!fdt_setprop_u32(blob, 0, "#size-cells", 2));
    resv = fdt_add_subnode(blob, 0, "reserved-memory");
    assert(!fdt_setprop_u32(blob, resv, "#address-cells", 2));
    assert(!fdt_setprop_u32(blob, resv, "#size-cells", 2));
    soc = fdt_add_subnode(blob, 0, "soc");
    node = fdt_add_subnode(blob, soc, "input@314600000");
    assert(node > 0);
    return blob;
}

static bool marked(void *blob)
{
    int node = fdt_path_offset(blob, "/soc/input@314600000");
    const char *s = fdt_getprop(blob, node, "apple,rtkit-handoff", NULL);

    return s && !strcmp(s, "mtp-scm-live-v1");
}

/* What Linux reads: each named region, and the inventory. */
static void check_fdt(void *blob)
{
    static const struct { const char *name; u32 off, size; bool dma; } want[] = {
        { "tables", 0, 0x8000, false }, { "startup", 0x10000, 0x10000, false },
        { "rx-immediate", 0x200000, 0x200000, true }, { "tx", 0x400000, 0x200000, true },
        { "rx-opportunistic", 0x600000, 0x10000, true }, { "rtkit", 0x610000, 0x1f0000, true },
    };
    int node = fdt_path_offset(blob, "/soc/input@314600000"), len, n = 0, sub;
    const fdt32_t *r = fdt_getprop(blob, node, "memory-region", &len);
    u32 client = fdt_get_phandle(blob, node);

    assert(marked(blob) && client && len == 4 * (int)ARRAY_SIZE(want));
    for (unsigned int i = 0; i < ARRAY_SIZE(want); i++) {
        int region = fdt_node_offset_by_phandle(blob, fdt32_to_cpu(r[i]));
        const fdt64_t *reg = fdt_getprop(blob, region, "reg", &len);
        const u8 *iommu;

        assert(reg && len == 16);
        assert(fdt64_to_cpu(reg[0]) == (u64)(uintptr_t)ram + want[i].off);
        assert(fdt64_to_cpu(reg[1]) == want[i].size);
        assert(fdt_getprop(blob, region, "no-map", NULL));
        assert(fdt_stringlist_search(blob, node, "memory-region-names", want[i].name) == (int)i);
        iommu = fdt_getprop(blob, region, "iommu-addresses", &len);
        assert(!!iommu == want[i].dma);
        /* No gap in what the device can write to. */
        if (want[i].dma)
            assert(want[i].off + want[i].size == (i + 1 < ARRAY_SIZE(want) ? want[i + 1].off : SZ_8M));
        if (iommu)
            assert(len == 20 && !memcmp(iommu + 4, reg, 16) && fdt32_ld((const void *)iommu) == client);
    }
    fdt_for_each_subnode(sub, blob, fdt_path_offset(blob, "/reserved-memory"))
        n++;
    assert(n == (int)ARRAY_SIZE(want));
    r = fdt_getprop(blob, node, "apple,rtkit-buffers", &len);
    assert(len == 4 * 20);
    for (int i = 0; i < 4; i++) {
        u64 dva = (u64)fdt32_to_cpu(r[5 * i + 1]) << 32 | fdt32_to_cpu(r[5 * i + 2]);

        assert((int)fdt32_to_cpu(r[5 * i]) == session.bufs[i].endpoint && dva == session.bufs[i].dva);
        assert(fdt32_to_cpu(r[5 * i + 3]) == session.bufs[i].size);
        assert(fdt32_to_cpu(r[5 * i + 4]) == session.bufs[i].is_mapped);
        if (!session.bufs[i].is_mapped)
            assert(dva >= (uintptr_t)ram + 0x610000 && dva + session.bufs[i].size <= (uintptr_t)ram + SZ_8M);
    }
}

static void test_session(void)
{
    u8 key[12] = { 1, 0, 0, 0x51 }, big[500] = { 0x75 };
    u32 *imm, *opp, *startup = (u32 *)(ram + 0x10000);
    u32 kept;
    void *blob;

    reset();
    assert(!apple_mtp_scm_start());
    assert(started == 1 && enables == 1 && allocs == 1 && uncached);
    /* Enabled once, after every announcement. */
    assert(enable_at_frames == 5 && pr->ready);
    imm = (u32 *)(uintptr_t)rings[0];
    opp = (u32 *)(uintptr_t)rings[1];
    assert(rings[0] == (uintptr_t)ram + 0x200000 && rings[2] == (uintptr_t)ram + 0x400000);
    assert(rings[1] == (uintptr_t)ram + 0x600000);

    /* The OS gets INIT x4 and READY x2, each whole and with its checksum. */
    kept = startup[0];
    assert(kept == 4 * (8 + 8 + 24 + 4) + 2 * (8 + 8 + 4 + 4));
    for (u32 pos = 0, n = 0; pos < kept; n++) {
        u8 *f = ram + 0x10008 + pos;
        u32 size = 12 + (f[2] | f[3] << 8), sum = 0;

        for (u32 i = 0; i < size; i += 4)
            sum += get_unaligned_le32(f + i);
        assert(sum == 0xffffffff && f[16] == (n == 3 || n == 5 ? 0xf1 : 0xf0));
        pos += size;
        assert(n < 6);
    }

    /* Keys, plain and timestamped, on either ring; nothing else is a key. */
    assert(!check());
    fw_send(0, 0x12, 2, 0, key, 12);
    assert(check() == 1 && nkeys == 1 && !memcmp(keys[0], key, 12));
    key[3] = 0x52;
    fw_send(1, 0x14, 2, 0, key, 12);
    assert(check() == 1 && nkeys == 2 && !memcmp(keys[1], key, 12));
    fw_send(0, 0x12, 1, 0, big, sizeof(big));
    fw_send(0, 0x12, 2, 0x40, key, 12);
    fw_send(0, 0x11, 0, 0x80, key, 2);
    assert(!check() && nkeys == 2);
    /* A damaged frame is dropped, the next one is not. */
    fw_send(0, 0x12, 2, 0, key, 12);
    ((u8 *)(imm + 2))[(imm[0] + SZ_2M - 8 - 8) % (SZ_2M - 8)] ^= 1;
    fw_send(0, 0x12, 2, 0, key, 12);
    assert(check() == 1 && nkeys == 3);

    /* Typed ahead: one key for each check, in order, and none is lost. */
    nkeys = 0;
    for (int i = 0; i < 12; i++) {
        key[3] = 0x04 + i;
        fw_send(0, 0x12, 2, 0, key, 12);
    }
    for (int i = 0; i < 12; i++)
        assert(check() == 1 && nkeys == i + 1 && keys[i][3] == 0x04 + i);
    assert(!check() && nkeys == 12);

    /* Every offset at which a frame can wrap. */
    for (int i = 0; i < 3000; i++) {
        nkeys = 0;
        fw_send(1, 0x12, 1, 0, big, 5 + i % 90);
        fw_send(1, 0x12, 2, 0, key, 12);
        assert(check() == 1 && nkeys == 1 && !memcmp(keys[0], key, 12) && opp[0] == opp[1]);
    }

    /* EFI runs the fixup more than once, also on the same table. */
    blob = new_fdt();
    for (int i = 0; i < 2; i++) {
        assert(!apple_mtp_scm_fdt_fixup(blob));
        check_fdt(blob);
    }
    assert(startup[0] == kept);
    /* A table without room is refused: the first one describes a live session. */
    fdt_pack(blob);
    assert(!fdt_delprop(blob, fdt_path_offset(blob, "/soc/input@314600000"), "memory-region"));
    fdt_pack(blob);
    assert(apple_mtp_scm_fdt_fixup(blob) && !marked(blob) && pr->published);

    /* A new buffer would be missing from the table. */
    struct apple_rtkit_buffer late = { .size = 0x1000 };
    assert(session.setup(session.cookie, &late) == -EBUSY);

    /* Handed over running: nothing stopped, unmapped or freed. */
    key[3] = 0x28;
    fw_send(0, 0x12, 2, 0, key, 12);
    u32 consumer = imm[1];
    assert(!apple_mtp_scm_remove(&dev));
    assert(asc[0x44 / 4] == 0x10 && mapped == 1 && !frees && !shutdowns && session_frees == 1);
    assert(imm[1] == consumer && imm[0] != consumer);
}

static void test_not_published(void)
{
    void *blob;

    /* No OS device tree, or not a usable session: stop it and give the DART back. */
    reset();
    assert(!apple_mtp_scm_start());
    assert(!apple_mtp_scm_remove(&dev));
    assert(!asc[0x44 / 4] && !mapped && shutdowns == 1 && session_frees == 1);

    reset();
    assert(!apple_mtp_scm_start());
    crash = true;
    assert(!check() && pr->failed && !check());
    blob = new_fdt();
    assert(!apple_mtp_scm_fdt_fixup(blob) && !marked(blob));
    assert(!apple_mtp_scm_remove(&dev));
    assert(!asc[0x44 / 4] && !mapped && !shutdowns);

    /* A producer outside the ring. */
    reset();
    assert(!apple_mtp_scm_start());
    *(u32 *)(uintptr_t)rings[0] = SZ_2M;
    assert(!check() && pr->failed);
    assert(!apple_mtp_scm_remove(&dev));
}

static void test_probe_errors(void)
{
    /* Running already: leave it alone. */
    reset();
    asc[0x44 / 4] = 0x10;
    assert(apple_mtp_scm_start() == -EBUSY && asc[0x44 / 4] == 0x10 && !allocs);

    /* The root entry is taken: nothing was started. */
    reset();
    map_error = -EBUSY;
    assert(apple_mtp_scm_start() == -EBUSY && !asc[0x44 / 4] && frees == 1 && !uncached);

    /* It ran, so its memory is not given out again. */
    reset();
    boot_error = -EPROTO;
    assert(apple_mtp_scm_start() == -EPROTO && !asc[0x44 / 4] && !mapped && !frees);
    /* "mtpkbd start" probes it again: the firmware does not start twice. */
    boot_error = 0;
    assert(apple_mtp_scm_start() == -EBUSY && !asc[0x44 / 4] && allocs == 1 && !started);
    reset();
    silent = true;
    assert(apple_mtp_scm_start() == -ETIMEDOUT && !asc[0x44 / 4] && !mapped && !frees);

    /* Memory below the device's window. */
    reset();
    window[0] += SZ_8M;
    assert(apple_mtp_scm_start() == -ENOMEM && frees == 1 && !mapped && !asc[0x44 / 4]);
    window[0] -= SZ_8M;
}

int main(void)
{
    assert(!posix_memalign((void **)&ram, SZ_8M, SZ_8M));
    window[0] = (uintptr_t)ram;
    window[1] = 4 * SZ_8M;
    test_session();
    test_not_published();
    test_probe_errors();
    free(dev.priv);
    free(ram);
    return 0;
}
'''


def test_apple_mtp_scm(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    driver = (repo / 'drivers/input/apple_mtp_scm.c').read_text()
    driver = re.sub(r'^#include .*\n', '', driver, flags=re.M)
    c, binary = tmp_path / 'scm.c', tmp_path / 'scm'
    c.write_text(HEAD + driver + TAIL)
    libfdt = repo / 'scripts/dtc/libfdt'
    subprocess.run(
        ['cc', '-std=gnu11', '-g', '-Wall', '-Wextra', '-Werror', '-Wno-sign-compare',
         '-Wno-unused-parameter', '-Wno-format', '-fsanitize=address,undefined',
         '-fno-sanitize=alignment', '-fno-sanitize-recover=all', '-I', str(libfdt), str(c),
         *[str(libfdt / (n + '.c')) for n in
           ('fdt', 'fdt_ro', 'fdt_rw', 'fdt_wip', 'fdt_sw', 'fdt_empty_tree', 'fdt_strerror',
            'fdt_addresses')],
         '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
