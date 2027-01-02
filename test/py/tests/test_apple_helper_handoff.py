# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Check the legacy MTP handoff against real libfdt, including refusal cases."""
from pathlib import Path
import subprocess


def test_helper_reserves_live_buffers(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    text = (repo / 'arch/arm/mach-apple/rtkit_helper.c').read_text()
    start = text.index('static int rtkit_helper_fdt_publish_j713(')
    production = text[start:text.index('/*\n * Describe the running session', start)]
    fixup = text.index('int apple_rtkit_helper_fdt_fixup(')
    production += text[fixup:text.index('static const struct udevice_id rtkit_helper_ids', fixup)]
    harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <errno.h>
#include <string.h>
#include <stdlib.h>
#include "libfdt.h"
typedef uint64_t u64;
typedef uint32_t u32;
typedef uint64_t phys_addr_t;
#define SZ_16K 16384
#define REG_CPU_CTRL 0x44
#define REG_CPU_CTRL_RUN 0x10
#define RTKIT_HELPER_MAX_BUFS 8
#define RTKIT_HELPER_HANDOFF "mtp-live-v1"
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define DM_FLAG_LEAVE_PD_ON 0x2000
struct udevice { int flags; const char *name; void *driver; };
struct uclass { int unused; };
struct rtkit_helper_buf { u64 dva; size_t size; };
struct apple_rtkit_buffer { void *buffer; u64 dva; size_t size; bool is_mapped; int endpoint; };
struct rtkit_helper_priv {
 void *rtk, *dart, *asc;
 int nbufs;
 bool handoff_published, input_ready;
 const void *published_fdt;
 struct rtkit_helper_buf bufs[8];
};
static struct rtkit_helper_priv priv;
static u32 ctrl;
static int bypass_error;
static struct rtkit_helper_priv *dev_get_priv(struct udevice *dev) { return &priv; }
static u32 readl(void *addr) { return ctrl; }
static int apple_dart_retain_session(void *dart) { return bypass_error; }
static int apple_dart_get_pt_pages(void *dart, phys_addr_t *pages, int max_pages)
{ (void)dart; (void)pages; (void)max_pages; return 0; }
static int apple_rtkit_get_buffers(void *rtk, struct apple_rtkit_buffer *buffers, size_t count)
{
 assert(count >= 3);
 buffers[0] = (struct apple_rtkit_buffer){.endpoint = 1, .dva = priv.bufs[0].dva, .size = 0x4000};
 buffers[1] = (struct apple_rtkit_buffer){.endpoint = 4, .dva = priv.bufs[1].dva, .size = 0x5000};
 buffers[2] = (struct apple_rtkit_buffer){.endpoint = 8, .dva = 0x394af8000ULL,
                                        .size = 0x4000, .is_mapped = true};
 if (!priv.nbufs) { buffers[0] = buffers[2]; return 1; }
 return 3;
}
static int rtkit_helper_fdt_node(void *blob, struct udevice *dev)
{ return fdt_path_offset(blob, "/mtp"); }
typedef int ofnode;
static ofnode dev_ofnode(struct udevice *dev) { return 1; }
static ofnode apple_mtp_input(ofnode helper) { return helper == 1 ? 2 : 0; }
static bool ofnode_valid(ofnode node) { return node > 0; }
static int ofnode_get_path(ofnode node, char *buf, int buflen)
{
 if (node != 2 || buflen <= (int)strlen("/fifo/input")) return -ENOSPC;
 strcpy(buf, "/fifo/input");
 return 0;
}
static void dev_or_flags(struct udevice *dev, int flags) { dev->flags |= flags; }
static struct udevice *active_dev;
static char driver_tag;
static int stops;
#define UCLASS_MISC 1
#define DM_DRIVER_GET(x) (&driver_tag)
#define uclass_id_foreach_dev(id, dev, uc) for (dev = active_dev, uc = NULL; dev && !uc; dev = NULL)
#define dev_warn(dev, ...) printf(__VA_ARGS__)
#define debug(...) ((void)0)
static bool device_active(struct udevice *dev) { return true; }
static bool rtkit_helper_j713_handoff(struct udevice *dev) { return true; }
static bool rtkit_helper_inventory_handoff(struct udevice *dev) { return false; }
static void __attribute__((noreturn)) panic(const char *fmt, ...)
{ assert(!fmt); abort(); }
static bool rtkit_helper_uses_dram(struct udevice *dev) { return false; }
static int rtkit_helper_fdt_publish(struct udevice *dev, void *blob) { assert(false); return -1; }
static void apple_dart_release_bypass(void *dart) {}
static void rtkit_helper_stop(struct udevice *dev)
{ stops++; priv.rtk = NULL; priv.input_ready = priv.handoff_published = false; }

''' + production + r'''
int main(void)
{
 for (int fault = 0; fault < 8; fault++) {
  char blob[4096];
  struct udevice dev = {.driver = &driver_tag};
  active_dev = &dev; stops = 0;
  assert(!fdt_create_empty_tree(blob, sizeof(blob)));
  if (fault != 5) assert(fdt_add_subnode(blob, 0, "mtp") >= 0);
  int fifo = fdt_add_subnode(blob, 0, "fifo");
  assert(fifo >= 0);
  assert(fdt_add_subnode(blob, fifo, "input") >= 0);
  int resv = fdt_add_subnode(blob, 0, "reserved-memory");
  assert(resv >= 0);
  assert(!fdt_setprop_u32(blob, resv, "#address-cells", 2));
  assert(!fdt_setprop_u32(blob, resv, "#size-cells", fault == 7 ? 1 : 2));
  assert(!fdt_setprop_empty(blob, resv, "ranges"));
  priv = (struct rtkit_helper_priv){.rtk = (void *)1, .dart = (void *)2, .nbufs = 2, .input_ready = fault != 6};
  priv.bufs[0] = (struct rtkit_helper_buf){0x9ffff0000ULL, 0x4000};
  priv.bufs[1] = (struct rtkit_helper_buf){0x9fffe0000ULL, 0x8000};
  ctrl = REG_CPU_CTRL_RUN; bypass_error = 0;
  if (fault == 1) priv.rtk = NULL;
  if (fault == 2) priv.nbufs = 9;
  if (fault == 3) ctrl = 0;
  if (fault == 4) bypass_error = -EPERM;
  int result = rtkit_helper_fdt_publish_j713(&dev, blob);
  if (fault) {
   assert(result < 0 && !priv.handoff_published && !dev.flags);
   assert(!apple_rtkit_helper_fdt_fixup(blob) && stops == 1);
   assert(!priv.rtk && !priv.input_ready && !priv.handoff_published);
   int mtp = fdt_path_offset(blob, "/mtp");
   if (mtp >= 0) {
    assert(!fdt_getprop(blob, mtp, "linux-enablement-mac,rtkit-inherited", NULL));
    const char *status = fdt_getprop(blob, mtp, "status", NULL);
    assert(status && !strcmp(status, "disabled"));
   }
   int inp = fdt_path_offset(blob, "/fifo/input");
   assert(inp >= 0);
   const char *istatus = fdt_getprop(blob, inp, "status", NULL);
   assert(istatus && !strcmp(istatus, "disabled"));
  } else {
   assert(!result && priv.handoff_published && (dev.flags & DM_FLAG_LEAVE_PD_ON));
   assert(fdt_num_mem_rsv(blob) == 0);
   for (int i = 0; i < 2; i++) {
    char path[96];
    snprintf(path, sizeof(path), "/reserved-memory/mtp-rtkit@%llx", (unsigned long long)priv.bufs[i].dva);
    int node = fdt_path_offset(blob, path), len;
    const fdt64_t *reg = fdt_getprop(blob, node, "reg", &len);
    assert(reg && len == 16);
    assert(fdt64_to_cpu(reg[0]) == priv.bufs[i].dva);
    assert(fdt64_to_cpu(reg[1]) == priv.bufs[i].size);
    assert(fdt_getprop(blob, node, "no-map", &len) && !len);
   }
   priv.handoff_published = false;
   assert(!apple_rtkit_helper_fdt_fixup(blob) && stops == 0);
   int len;
   const fdt32_t *v = fdt_getprop(blob, fdt_path_offset(blob, "/mtp"),
      "linux-enablement-mac,rtkit-inherited", &len);
   assert(v && len == 4 && fdt32_to_cpu(*v) == 1);
   int mtp = fdt_path_offset(blob, "/mtp");
   const char *typed = fdt_getprop(blob, mtp, "apple,rtkit-handoff", NULL);
   assert(typed && !strcmp(typed, "mtp-live-v1"));
   const fdt32_t *inventory = fdt_getprop(blob, mtp, "apple,rtkit-buffers", &len);
   assert(inventory && len == 15 * 4);
   assert(fdt32_to_cpu(inventory[0]) == 1 && fdt32_to_cpu(inventory[5]) == 4);
   assert(fdt32_to_cpu(inventory[10]) == 8 && fdt32_to_cpu(inventory[14]) == 1);
   assert(fdt32_to_cpu(inventory[8]) == 0x5000); /* Not rounded reservation size. */
   const fdt32_t *regions = fdt_getprop(blob, mtp, "memory-region", &len);
   assert(regions && len == 2 * 4);
   for (int i = 0; i < 2; i++) {
    int node = fdt_node_offset_by_phandle(blob, fdt32_to_cpu(regions[i]));
    assert(node >= 0 && fdt_getprop(blob, node, "no-map", NULL));
   }
   priv.nbufs = 0; /* A session using SRAM alone needs no DRAM phandle array. */
   assert(!apple_rtkit_helper_fdt_fixup(blob));
   mtp = fdt_path_offset(blob, "/mtp");
   assert(!fdt_getprop(blob, mtp, "memory-region", NULL));
   char failed[4096], saved[4096];
   memcpy(saved, blob, sizeof(blob));
   assert(!fdt_open_into(blob, failed, sizeof(failed)));
   int r = fdt_path_offset(failed, "/reserved-memory");
   assert(!fdt_setprop_u32(failed, r, "#size-cells", 1));
   assert(apple_rtkit_helper_fdt_fixup(failed) < 0 && stops == 0);
   assert(priv.rtk && priv.input_ready && priv.handoff_published);
   assert(!memcmp(saved, blob, sizeof(blob)));
   assert(fdt_getprop(blob, fdt_path_offset(blob, "/mtp"), "apple,rtkit-handoff", NULL));
   assert(!fdt_getprop(failed, fdt_path_offset(failed, "/mtp"), "apple,rtkit-handoff", NULL));
   /* Failure while republishing the original table keeps it unchanged. */
   bypass_error = -EPERM;
   assert(!apple_rtkit_helper_fdt_fixup(blob) && stops == 0);
   assert(!memcmp(saved, blob, sizeof(blob)) && priv.handoff_published);
  }
 }
 return 0;
}
'''
    source = tmp_path / 'helper.c'
    source.write_text(harness)
    binary = tmp_path / 'helper'
    libfdt = repo / 'scripts/dtc/libfdt'
    sources = [libfdt / (n + '.c') for n in ('fdt', 'fdt_ro', 'fdt_rw', 'fdt_sw', 'fdt_wip', 'fdt_empty_tree', 'fdt_strerror', 'fdt_addresses')]
    subprocess.run(['cc', '-D_GNU_SOURCE', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-Wno-format', '-I', str(libfdt), str(source), *map(str, sources), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_live_helper_without_keyboard_keeps_booting(tmp_path):
    '''M2/M3 laptops: no handoff is published, so the boot goes on without it.'''
    repo = Path(__file__).resolve().parents[3]
    text = (repo / 'arch/arm/mach-apple/rtkit_helper.c').read_text()
    start = text.index('static void rtkit_helper_fdt_disable')
    production = text[start:text.index('static const struct udevice_id rtkit_helper_ids', start)]
    harness = r'''
#include <assert.h>
#include <errno.h>
#include <setjmp.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "libfdt.h"
typedef uint64_t u64;
typedef uint32_t u32;
#define REG_CPU_CTRL 0x44
#define REG_CPU_CTRL_RUN 0x10
#define RTKIT_HELPER_MAX_BUFS 8
#define RTKIT_HELPER_HANDOFF "mtp-live-v1"
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
struct udevice { const char *name; void *driver; };
struct uclass { int unused; };
struct rtkit_helper_buf { u64 dva; size_t size; };
struct apple_rtkit_buffer { void *buffer; u64 dva; size_t size; bool is_mapped; int endpoint; };
struct rtkit_helper_priv {
 void *rtk, *asc;
 struct udevice *dart;
 int nbufs;
 u32 dart_sid;
 bool handoff_published, input_ready;
 const void *published_fdt;
 struct rtkit_helper_buf bufs[8];
};
static struct rtkit_helper_priv priv;
static struct udevice dart = {.name = "dart"}, *active_dev;
static char driver_tag;
static int stops, releases, buffers_used;
static jmp_buf panicked;
static struct rtkit_helper_priv *dev_get_priv(struct udevice *dev) { return &priv; }
static u32 readl(void *addr) { return REG_CPU_CTRL_RUN; }
static int apple_dart_retain_bypass(struct udevice *d) { return 0; }
static void apple_dart_release_bypass(struct udevice *d) { releases++; }
static int apple_rtkit_get_buffers(void *rtk, struct apple_rtkit_buffer *b, size_t count)
{
 memset(b, 0, count * sizeof(*b));
 return buffers_used;
}
static int rtkit_helper_fdt_node(void *blob, struct udevice *dev)
{ return fdt_path_offset(blob, dev == &dart ? "/dart" : "/mtp"); }
typedef int ofnode;
static ofnode dev_ofnode(struct udevice *dev) { return 1; }
static ofnode apple_mtp_input(ofnode helper) { return 2; }
static bool ofnode_valid(ofnode node) { return node > 0; }
static int ofnode_get_path(ofnode node, char *buf, int len) { strcpy(buf, "/fifo/input"); return 0; }
#define UCLASS_MISC 1
#define DM_DRIVER_GET(x) (&driver_tag)
#define uclass_id_foreach_dev(id, dev, uc) for (dev = active_dev, uc = NULL; dev && !uc; dev = NULL)
#define dev_warn(dev, ...) printf(__VA_ARGS__)
#define debug(...) ((void)0)
static bool device_active(struct udevice *dev) { return true; }
static bool rtkit_helper_j713_handoff(struct udevice *dev) { return false; }
static bool rtkit_helper_inventory_handoff(struct udevice *dev) { return true; }
static bool rtkit_helper_uses_dram(struct udevice *dev) { return true; }
static int rtkit_helper_fdt_publish_j713(struct udevice *dev, void *blob) { abort(); }
static void __attribute__((noreturn)) panic(const char *fmt, ...) { longjmp(panicked, 1); }
static void rtkit_helper_stop(struct udevice *dev)
{ stops++; priv.rtk = NULL; priv.nbufs = 0; priv.input_ready = priv.handoff_published = false; }

''' + production + r'''
static void make_tree(char *blob, int size)
{
 assert(!fdt_create_empty_tree(blob, size));
 assert(!fdt_setprop_u32(blob, 0, "#address-cells", 2));
 assert(!fdt_setprop_u32(blob, 0, "#size-cells", 2));
 assert(fdt_add_subnode(blob, 0, "mtp") >= 0);
 assert(fdt_add_subnode(blob, 0, "dart") >= 0);
 int fifo = fdt_add_subnode(blob, 0, "fifo");
 assert(fdt_add_subnode(blob, fifo, "input") >= 0);
 int resv = fdt_add_subnode(blob, 0, "reserved-memory");
 assert(!fdt_setprop_u32(blob, resv, "#address-cells", 2));
 assert(!fdt_setprop_u32(blob, resv, "#size-cells", 2));
}

static const char *prop(char *blob, const char *path, const char *name)
{ return fdt_getprop(blob, fdt_path_offset(blob, path), name, NULL); }

int main(void)
{
 struct udevice dev = {.name = "mtp", .driver = &driver_tag};
 char blob[4096], bad[4096];

 active_dev = &dev;
 /* 0: ready. 1: no READY from the keyboard. 2: three buffers, not four. */
 for (int fault = 0; fault < 3; fault++) {
  make_tree(blob, sizeof(blob));
  priv = (struct rtkit_helper_priv){.rtk = (void *)1, .asc = (void *)2, .dart = &dart,
         .nbufs = 1, .input_ready = fault != 1, .bufs = {{0x9ffff0000ULL, 0x4000}}};
  buffers_used = fault == 2 ? 3 : 4;
  stops = releases = 0;
  if (setjmp(panicked)) { fprintf(stderr, "fault %d: reset before GRUB\n", fault); return 1; }
  assert(!apple_rtkit_helper_fdt_fixup(blob));
  if (!fault) {
   assert(!stops && priv.handoff_published);
   assert(prop(blob, "/mtp", "apple,rtkit-handoff") && !prop(blob, "/mtp", "status"));
   continue;
  }
  /* A second tree for the same boot gets the same treatment. */
  for (int again = 0; again < 2; again++) {
   assert(stops == again + 1 && !priv.handoff_published);
   assert(!prop(blob, "/mtp", "apple,rtkit-handoff"));
   assert(!prop(blob, "/mtp", "memory-region"));
   assert(!prop(blob, "/dart", "apple,bypass-handoff-streams"));
   assert(!strcmp(prop(blob, "/mtp", "status"), "disabled"));
   assert(!strcmp(prop(blob, "/fifo/input", "status"), "disabled"));
   assert(fdt_first_subnode(blob, fdt_path_offset(blob, "/reserved-memory")) < 0);
   if (!again) {
    make_tree(blob, sizeof(blob));
    assert(!apple_rtkit_helper_fdt_fixup(blob));
   }
  }
 }

 /* A tree already promises the session: a bad second one must still stop the boot. */
 make_tree(blob, sizeof(blob));
 priv = (struct rtkit_helper_priv){.rtk = (void *)1, .asc = (void *)2, .dart = &dart,
        .nbufs = 1, .input_ready = true, .bufs = {{0x9ffff0000ULL, 0x4000}}};
 buffers_used = 4;
 stops = 0;
 if (setjmp(panicked))
  return stops;
 assert(!apple_rtkit_helper_fdt_fixup(blob) && priv.handoff_published);
 make_tree(bad, sizeof(bad));
 assert(!fdt_setprop_u32(bad, fdt_path_offset(bad, "/reserved-memory"), "#size-cells", 1));
 apple_rtkit_helper_fdt_fixup(bad);
 fprintf(stderr, "a bad tree after a published session was let through\n");
 return 1;
}
'''
    source = tmp_path / 'live.c'
    source.write_text(harness)
    binary = tmp_path / 'live'
    libfdt = repo / 'scripts/dtc/libfdt'
    sources = [libfdt / (n + '.c') for n in ('fdt', 'fdt_ro', 'fdt_rw', 'fdt_sw', 'fdt_wip', 'fdt_empty_tree', 'fdt_strerror', 'fdt_addresses')]
    subprocess.run(['cc', '-D_GNU_SOURCE', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-Wno-format', '-I', str(libfdt), str(source), *map(str, sources), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_helper_stops_dma_before_reclaiming(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    text = (repo / 'arch/arm/mach-apple/rtkit_helper.c').read_text()
    start = text.index('static void rtkit_helper_stop(')
    production = text[start:text.index('static int rtkit_helper_remove(', start)]
    harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
typedef uint32_t u32;
#define REG_CPU_CTRL 0x44
#define REG_CPU_CTRL_RUN 0x10
#define APPLE_RTKIT_PWR_STATE_QUIESCED 0x10
struct udevice { int unused; };
struct rtkit_helper_priv {
 void *rtk, *asc, *dart;
 bool handoff_published, input_ready;
 const void *published_fdt;
 int nbufs;
};
static struct rtkit_helper_priv priv;
static u32 ctrl;
static int shutdown_error, quiesces, frees, releases, flushed;
static struct rtkit_helper_priv *dev_get_priv(struct udevice *d) { return &priv; }
static int apple_rtkit_shutdown(void *rtk, int state)
{ assert(ctrl & REG_CPU_CTRL_RUN); quiesces++; return shutdown_error; }
static u32 readl(void *addr) { if (!(ctrl & REG_CPU_CTRL_RUN)) flushed++; return ctrl; }
static void writel(u32 value, void *addr) { ctrl = value; }
static void apple_rtkit_free(void *rtk)
{
 assert(!(ctrl & REG_CPU_CTRL_RUN) && flushed);
 assert(!priv.handoff_published && !priv.input_ready);
 frees++;
}
static void apple_dart_release_bypass(void *dart)
{ assert(!priv.rtk && !(ctrl & REG_CPU_CTRL_RUN)); releases++; }
''' + production + r'''
int main(void)
{
 struct udevice dev;
 for (shutdown_error = -1; shutdown_error <= 0; shutdown_error++) {
  priv = (struct rtkit_helper_priv){.rtk = (void *)1, .asc = (void *)2,
         .dart = (void *)3, .handoff_published = true, .input_ready = true, .nbufs = 2};
  ctrl = REG_CPU_CTRL_RUN | 1;
  quiesces = frees = releases = flushed = 0;
  rtkit_helper_stop(&dev);
  assert(ctrl == 1 && quiesces == 1 && frees == 1 && releases == 1);
  assert(!priv.nbufs && !priv.rtk);
  rtkit_helper_stop(&dev); /* Failed repeated FDT preparation is harmless. */
  assert(quiesces == 1 && frees == 1 && releases == 2);
 }
 return 0;
}
'''
    source = tmp_path / 'stop.c'
    source.write_text(harness)
    binary = tmp_path / 'stop'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-Wno-unused-parameter', str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_j713_finishes_late_startup_requests(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    text = (repo / 'arch/arm/mach-apple/board.c').read_text()
    start = text.index('ofnode apple_mtp_input(ofnode helper)')
    prepare = text.index('static int j713_prepare_input(ofnode node)')
    production = text[start:text.index('\n}', prepare) + 2]
    harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
typedef int ofnode;
typedef uint64_t fdt_addr_t;
typedef unsigned long ulong;
#define UCLASS_MISC 1
#define FDT_ADDR_T_NONE UINT64_MAX
#define debug(...) ((void)0)
struct udevice { int unused; };
static struct udevice helper;
static int polls, fault, ready;
static ulong ticks;
static int ofnode_valid(ofnode n) { return n != 0; }
static int uclass_get_device_by_ofnode(int cls, ofnode n, struct udevice **dev)
{ assert(n == 1 && fault < 4); *dev = &helper; return fault == 1 ? -EIO : 0; }
#define ofnode_for_each_compatible_node(n, c) for (n = 2; n == 2; n++)
static ofnode ofnode_null(void) { return 0; }
static int ofnode_is_enabled(ofnode n) { return fault != n + 4; }
static int ofnode_equal(ofnode a, ofnode b) { return a == b; }
static ofnode ofnode_get_parent(ofnode n) { return 4; }
static ofnode ofnode_find_subnode(ofnode n, const char *s)
{ assert(n == 2 && !strcmp(s, "keyboard")); return fault == 4 ? 0 : 3; }
static ofnode ofnode_parse_phandle(ofnode n, const char *s, int i)
{ assert(!strcmp(s, "apple,helper-cpu")); return fault == 5 ? 8 : 1; }
static int ofnode_stringlist_search(ofnode n, const char *p, const char *s) { return 3; }
static fdt_addr_t ofnode_get_addr_index(ofnode n, int index) { return 0x394b34000; }
static uint32_t readl(void *addr)
{ assert((uintptr_t)addr == 0x394b3402c); return fault == 0 && polls >= 3 ? 8 : 0; }
static ulong get_timer(ulong base) { return ticks - base; }
static int apple_rtkit_helper_poll(struct udevice *dev, ulong timeout)
{ assert(!timeout); polls++; return fault == 3 ? -EIO : 0; }
static void udelay(unsigned usec) { ticks++; }
static void apple_rtkit_helper_input_ready(struct udevice *dev) { ready++; }
''' + production + r'''
int main(void)
{
 /* No enabled retained MTP: nothing is started. */
 assert(j713_prepare_input(0) == -ENODEV && !polls && !ready);
 for (fault = 4; fault <= 8; fault++)
  assert(j713_prepare_input(1) == -ENODEV && !polls && !ready);
 for (fault = 0; fault < 4; fault++) {
  polls = ticks = ready = 0;
  assert(j713_prepare_input(1) == (fault == 0 ? 0 : fault == 2 ? -ETIMEDOUT : -EIO));
  assert(ready == (fault == 0));
  if (fault == 0) assert(polls == 3);
  if (fault == 1) assert(!polls);
  if (fault == 2) assert(polls == 2000);
  if (fault == 3) assert(polls == 1);
 }
 return 0;
}
'''
    source = tmp_path / 'startup.c'
    source.write_text(harness)
    binary = tmp_path / 'startup'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_helper_stopped_poll_and_frozen_inventory(tmp_path):
    """A published handoff cannot acquire new firmware-visible buffers."""
    import re
    root = Path(__file__).resolve().parents[3]
    text = (root / 'arch/arm/mach-apple/rtkit_helper.c').read_text()
    def function(name):
        match = re.search(r'^(?:static )?(?:int|bool|void) ' + name + r'\([^;{}]*\)\s*\{', text, re.M)
        assert match, name
        start, end, depth = match.start(), match.end(), 1
        while depth:
            depth += (text[end] == '{') - (text[end] == '}')
            end += 1
        return text[start:end] + '\n'
    unit = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <errno.h>
typedef uint64_t u64;typedef uint32_t u32;typedef unsigned long ulong;
typedef uint64_t fdt_size_t;typedef uint64_t fdt_addr_t;typedef uint64_t phys_addr_t;
#define SZ_16K 16384
#define LMB_NOOVERWRITE 1
#define ALIGN(v,a) (((v)+(a)-1)&~((a)-1))
#define ALIGN_DOWN(v,a) ((v)&~((a)-1))
#define FDT_ADDR_T_NONE UINT64_MAX
#define APPLE_RTKIT_EP_OSLOG 8
#define RTKIT_HELPER_MAX_BUFS 8
#define DM_FLAG_LEAVE_PD_ON 0x2000
#define dev_err(...) ((void)0)
struct rtkit_helper_buf {u64 dva;size_t size;};
struct rtkit_helper_priv {
 void *rtk,*dart;u64 dma_end;bool handoff_published,input_ready,sram_stolen;int nbufs;
 struct rtkit_helper_buf bufs[8];
};
struct udevice {struct rtkit_helper_priv *priv;bool active;u32 flags;};
struct apple_rtkit_buffer {void *buffer;u64 dva;size_t size;bool is_mapped;int endpoint;};
static unsigned allocs,polls,sram_reads;static unsigned char arena[65536];
static void *dev_get_priv(struct udevice *d){return d->priv;}
static bool device_active(struct udevice *d){return d->active;}
static u32 dev_get_flags(struct udevice *d){return d->flags;}
static bool apple_dart_is_bypass(void *d){(void)d;return true;}
static int apple_dart_map_identity(void *d,phys_addr_t pa,size_t sz){(void)d;(void)pa;(void)sz;return 0;}
static long lmb_free(phys_addr_t b,size_t s,int f){(void)b;(void)s;(void)f;return 0;}
static void free(void *p){(void)p;}
static int apple_rtkit_poll(void *rtk,ulong timeout){assert(rtk==(void *)1&&timeout==0);polls++;return 0;}
static bool rtkit_helper_uses_dram(struct udevice *d){(void)d;return true;}
static void *rtkit_helper_alloc(struct rtkit_helper_priv *p,size_t size){(void)p;assert(size<=sizeof(arena));allocs++;return arena;}
static fdt_addr_t dev_read_addr_size_name(struct udevice *d,const char *n,fdt_size_t *size){
 (void)d;assert(!strcmp(n,"sram"));sram_reads++;*size=65536;return 0x100000;
}
static void flush_dcache_range(ulong start,ulong end){assert(end>=start);}
static u64 map_to_sysmem(void *p){assert(p==arena);return 0x200000;}
'''
    for name in ('shmem_setup', 'apple_rtkit_helper_poll', 'apple_rtkit_helper_input_prepared',
                 'apple_rtkit_helper_input_retained', 'apple_rtkit_helper_input_failed'):
        unit += function(name)
    unit += r'''
int main(void){
 struct rtkit_helper_priv p={.rtk=(void *)1,.input_ready=true};
 struct udevice d={.priv=&p,.active=true};
 assert(apple_rtkit_helper_input_prepared(&d));assert(!apple_rtkit_helper_poll(&d,0)&&polls==1);
 p.rtk=NULL;assert(!apple_rtkit_helper_input_prepared(&d));
 assert(apple_rtkit_helper_poll(&d,0)==-ENODEV&&polls==1);
 d.priv=NULL;assert(apple_rtkit_helper_poll(&d,0)==-ENODEV&&polls==1);
 assert(!apple_rtkit_helper_input_prepared(&d));
 d.flags=DM_FLAG_LEAVE_PD_ON;assert(apple_rtkit_helper_input_retained(&d));
 d.priv=&p;p.rtk=(void *)1;
 struct apple_rtkit_buffer b={.size=0x2000,.endpoint=1};
 assert(!shmem_setup(&d,&b)&&allocs==1&&p.nbufs==1&&b.dva==0x200000);
 p.handoff_published=true;
 struct apple_rtkit_buffer late={.size=0x4000,.endpoint=4};
 assert(shmem_setup(&d,&late)==-EBUSY&&allocs==1&&p.nbufs==1&&!late.buffer&&!late.dva);
 late.is_mapped=true;late.dva=0x100000;
 assert(shmem_setup(&d,&late)==-EBUSY&&!sram_reads&&allocs==1&&p.nbufs==1);
 apple_rtkit_helper_input_failed(&d);assert(p.input_ready);
 p.handoff_published=false;apple_rtkit_helper_input_failed(&d);assert(!p.input_ready);
 return 0;
}
'''
    c, binary = tmp_path / 'frozen.c', tmp_path / 'frozen'
    c.write_text(unit)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=undefined', '-fno-sanitize-recover=all',
                    str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_published_j713_remove_never_stops_firmware_on_dart_failure(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    text = (repo / 'arch/arm/mach-apple/rtkit_helper.c').read_text()
    start = text.index('static int rtkit_helper_remove(')
    production = text[start:text.index('int apple_rtkit_helper_poll(', start)]
    unit = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <errno.h>
#include <setjmp.h>
#define debug(...) ((void)0)
struct rtkit_helper_priv { bool handoff_published;void *rtk,*dart; };
struct udevice { const char *name;struct rtkit_helper_priv *priv; };
static int retention_error,stops,frees,panics;static bool j713=true,j613;
static jmp_buf boundary;
static void *dev_get_priv(struct udevice *d) { return d->priv; }
static int apple_dart_retain_bypass(void *d) { assert(d);return retention_error; }
static int apple_dart_retain_session(void *d) { assert(d);return retention_error; }
static bool rtkit_helper_j713_handoff(struct udevice *d) { assert(d);return j713; }
static bool rtkit_helper_inventory_handoff(struct udevice *d) { assert(d);return j613; }
static void apple_rtkit_free(void *r) { assert(r);frees++; }
static void rtkit_helper_stop(struct udevice *d) { d->priv->rtk=NULL;stops++; }
static void __attribute__((noreturn)) panic(const char *fmt,...) {
 assert(fmt);panics++;longjmp(boundary,1);
}
''' + production + r'''
int main(void) {
 struct rtkit_helper_priv p={.handoff_published=true,.rtk=(void *)1,.dart=(void *)2};
 struct udevice d={.name="mtp",.priv=&p};retention_error=-ENODEV;
 if(!setjmp(boundary)){rtkit_helper_remove(&d);assert(false);}
 assert(panics==1&&!stops&&!frees&&p.rtk&&p.handoff_published);
 retention_error=0;assert(!rtkit_helper_remove(&d));assert(frees==1&&!stops&&!p.rtk);
 p.rtk=(void *)1;p.handoff_published=false;
 assert(!rtkit_helper_remove(&d)&&stops==1&&!p.rtk);
 p.rtk=(void *)1;p.handoff_published=true;j713=false;retention_error=-EINVAL;
 assert(!rtkit_helper_remove(&d)&&stops==2&&!p.rtk&&panics==1);
 p.rtk=(void *)1;p.handoff_published=true;j613=true;
 if(!setjmp(boundary)){rtkit_helper_remove(&d);assert(false);}
 assert(panics==2&&stops==2&&p.rtk&&p.handoff_published);
 return 0;
}
'''
    c, binary = tmp_path / 'remove.c', tmp_path / 'remove'
    c.write_text(unit)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=undefined', '-fno-sanitize-recover=all',
                    str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_mtp_helper_requires_usable_stream(tmp_path):
    root = Path(__file__).resolve().parents[3]
    text = (root / 'arch/arm/mach-apple/rtkit_helper.c').read_text()
    cap = text.index('enum rtkit_helper_mode {')
    mode = text[cap:text.index('bool apple_rtkit_helper_retained(', cap)]
    ret_fn = text.index('bool apple_rtkit_helper_retained(')
    board = (root / 'arch/arm/mach-apple/board.c').read_text()
    board_start = board.index('static ofnode apple_retained_mtp(void)')
    select = board[board_start:board.index('\n}', board_start) + 2]
    start = text.index('bool apple_rtkit_helper_allowed(')
    end = text.index('\n}', start) + 2
    unit = r'''
#include <assert.h>
#include <stdbool.h>
#include <string.h>
typedef int ofnode;
struct ofnode_phandle_args { int node, args_count; unsigned int args[5]; };
static bool enabled, halted, disabled, has_sram = true;
static int streams = 1, cells = 1, sid = 1, second_node = 42, error;
static bool apple_mtp_halted_for_os(void) { return halted; }
static bool ofnode_is_enabled(ofnode n) { return n && !disabled; }
static bool ofnode_equal(ofnode a, ofnode b) { return a == b; }
static int ofnode_stringlist_search(ofnode n, const char *prop, const char *s) {
    assert(n && !strcmp(prop, "reg-names") && !strcmp(s, "sram"));
    return has_sram ? 1 : -1;
}
static int ofnode_count_phandle_with_args(ofnode node, const char *name,
                                         const char *keys, int count) {
    assert(node && !strcmp(name, "iommus"));
    assert(!strcmp(keys, "#iommu-cells") && !count);
    return streams;
}
static int ofnode_parse_phandle_with_args(ofnode n, const char *name,
                                          const char *keys, int count, int i,
                                          struct ofnode_phandle_args *args) {
    assert(i >= 0 && i < ofnode_count_phandle_with_args(n, name, keys, count));
    args->node = i ? second_node : 42;
    args->args_count = cells;
    args->args[0] = i ? (unsigned int)i : (unsigned int)sid;
    return error;
}
#define CONFIG_APPLE_MTP_KEYB 1
#define IS_ENABLED(x) (enabled)
static bool ofnode_device_is_compatible(ofnode node, const char *compat) {
    if (!strcmp(compat, "apple,mtp"))
        return node != 0;
    return node && node != 2 && !strcmp(compat, "apple,rtk-helper-asc4");
}
typedef unsigned long fdt_size_t;
#define SZ_1M (1UL << 20)
#define FDT_ADDR_T_NONE (~0UL)
struct udevice { int node; fdt_size_t size; };
#define dev_ofnode(d) ((d)->node)
static unsigned long dev_read_addr_size_name(struct udevice *d, const char *name,
                                             fdt_size_t *size) {
    assert(!strcmp(name, "sram"));
    *size = d->size;
    return d->size ? 0 : FDT_ADDR_T_NONE;
}
static int board_mtp = 1;
static bool keep, missing, explicit_power;
static bool apple_rtkit_helper_keeps_running(int n) { (void)n; return keep; }
static ofnode apple_mtp_input(int n) { return missing ? 0 : n + 10; }
static bool ofnode_read_bool(int n, const char *key) {
    assert(!strcmp(key, "apple,no-stm"));
    return n == 13;
}
static int ofnode_find_subnode(int n, const char *name) {
    if (!strcmp(name, "multi-touch"))
        return 21;
    assert(!strcmp(name, "stm"));
    return n == 16 ? 0 : 20;
}
static int ofnode_read_u32_default(int n, const char *key, int fallback) {
    assert(n == 21 && !strcmp(key, "apple,power-method"));
    return explicit_power ? 2 : fallback;
}
#define ofnode_null() 0
#define ofnode_valid(n) ((n) > 0)
#define ofnode_for_each_compatible_node(n, c) for (n = board_mtp; n; n = 0)
''' + mode + text[ret_fn:text.index('\n}', ret_fn) + 2] + select + text[start:end] + r'''
int main(void) {
    sid = 0;
    assert(!apple_rtkit_helper_allowed(1));
    assert(!apple_rtkit_helper_allowed(3));
    assert(!apple_rtkit_helper_allowed(4));
    enabled = true;
    assert(apple_retained_mtp() == 1);
    assert(apple_rtkit_helper_live(1));
    struct udevice dev = {1, 0};
    assert(rtkit_helper_uses_dram(&dev));
    dev.size = 0xc4000;
    assert(rtkit_helper_uses_dram(&dev));
    dev.size = SZ_1M;
    assert(!rtkit_helper_uses_dram(&dev));
    dev.node = 3;
    assert(rtkit_helper_uses_dram(&dev));
    dev.node = 2;
    assert(!rtkit_helper_uses_dram(&dev));
    board_mtp = 3;
    assert(!apple_retained_mtp());
    board_mtp = 5;
    assert(apple_retained_mtp() == 5);
    disabled = true;
    assert(!apple_retained_mtp());
    disabled = false;
    assert(!apple_rtkit_helper_allowed(6)); /* No STM description */
    missing = true;
    assert(!apple_rtkit_helper_allowed(5));
    missing = false;
    /* keep-running MTP on stream 0 cannot use the single-stream bypass handoff. */
    keep = true;
    assert(!apple_rtkit_helper_allowed(5));
    /* keep-running MTP with stream 1, linked keyboard, SRAM and MTP_KEYB is allowed
     * regardless of SoC compatible (covers T8112, T8122, T6030, T6031, T6034...). */
    sid = 1;
    assert(apple_rtkit_helper_allowed(5));
    assert(apple_rtkit_helper_allowed(2));
    assert(apple_rtkit_helper_live(5));
    assert(!apple_retained_mtp());
    /* Non-MTP keep-running helper has no keyboard handoff path. */
    assert(!apple_rtkit_helper_allowed(0));
    /* Missing keyboard, SRAM, MTP_KEYB, multi-stream, or 5-cell IOMMU -> refused. */
    missing = true;
    assert(!apple_rtkit_helper_allowed(5));
    missing = false;
    has_sram = false;
    assert(!apple_rtkit_helper_allowed(5));
    has_sram = true;
    enabled = false;
    assert(!apple_rtkit_helper_allowed(5));
    enabled = true;
    cells = 5;
    assert(!apple_rtkit_helper_allowed(5));
    cells = 1;
    streams = 2;
    assert(!apple_rtkit_helper_allowed(5));
    streams = 1;
    keep = false;
    assert(!apple_retained_mtp());
    assert(!apple_rtkit_helper_live(5));
    explicit_power = true;
    assert(apple_retained_mtp() == 5);
    explicit_power = false;
    assert(apple_rtkit_helper_allowed(0));
    for (streams = -1; streams <= 2; streams++)
        assert(apple_rtkit_helper_allowed(2) == (streams == 1));
    /* Retained multi-stream helpers on one DART (e.g. T6050) are allowed. */
    streams = 2;
    sid = 0;
    assert(apple_rtkit_helper_allowed(4));
    assert(!apple_rtkit_helper_allowed(3));
    second_node = 99;
    assert(!apple_rtkit_helper_allowed(4));
    second_node = 42;
    cells = 5;
    assert(!apple_rtkit_helper_allowed(4));
    cells = 1;
    streams = 1;
    sid = 0;
    assert(!apple_rtkit_helper_allowed(2));
    assert(apple_rtkit_helper_allowed(1));
    assert(apple_rtkit_helper_allowed(3));
    assert(apple_rtkit_helper_allowed(4));
    assert(apple_rtkit_helper_allowed(5));
    sid = 2;
    assert(!apple_rtkit_helper_allowed(2));
    assert(!apple_rtkit_helper_allowed(5));
    sid = 1;
    cells = 5;
    assert(apple_rtkit_helper_allowed(2));
    cells = 2;
    assert(!apple_rtkit_helper_allowed(2));
    cells = 0;
    assert(!apple_rtkit_helper_allowed(2));
    cells = 1;
    error = -1;
    assert(!apple_rtkit_helper_allowed(2));
    error = 0;
    disabled = true;
    assert(!apple_rtkit_helper_allowed(2));
    disabled = false;
    halted = true;
    /* Legacy, keep-running, and no-STM helpers stay untouched when halted. */
    assert(!apple_rtkit_helper_allowed(2));
    assert(!apple_rtkit_helper_allowed(5));
    keep = true;
    assert(!apple_rtkit_helper_allowed(5));
    keep = false;
    sid = 0;
    assert(!apple_rtkit_helper_allowed(3));
    assert(!apple_rtkit_helper_allowed(6));
    /* Retained MTP helpers (e.g. J604, J715) hand the first epoch over live. */
    assert(apple_rtkit_helper_allowed(5));
    enabled = false;
    assert(!apple_rtkit_helper_allowed(5));
    enabled = true;
    missing = true;
    assert(!apple_rtkit_helper_allowed(5));
    missing = false;
    return 0;
}
'''
    c, binary = tmp_path / 'helper_allowed.c', tmp_path / 'helper_allowed'
    c.write_text(unit)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_dma_window_requires_dram_overlap(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    text = (repo / 'arch/arm/mach-apple/rtkit_helper.c').read_text()
    start = text.index('static void rtkit_helper_read_dma_window(')
    end = text.index('static void *rtkit_helper_alloc(', start)
    production = text[start:end]
    unit = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
typedef uint64_t u64;
typedef uint32_t u32;
#define UCLASS_IOMMU 1
struct global_data { unsigned long ram_base; unsigned long ram_top; };
static struct global_data mock_gd;
static struct global_data *gd = &mock_gd;
struct ofnode_phandle_args { int node; int args_count; u32 args[1]; };
struct udevice { void *priv; };
struct rtkit_helper_priv { u64 dma_start, dma_end; struct udevice *dart; u32 dart_sid; };
static void *dev_get_priv(struct udevice *dev) { return dev->priv; }
static int mock_phandle_rc;
static u64 mock_range[2];
static int mock_range_rc;
static struct udevice mock_dart;
static int dev_read_phandle_with_args(struct udevice *dev, const char *list,
                                      const char *cells, int cell_count,
                                      int index, struct ofnode_phandle_args *out)
{
    (void)dev; (void)list; (void)cells; (void)cell_count; (void)index;
    if (mock_phandle_rc)
        return mock_phandle_rc;
    out->node = 1;
    out->args_count = 1;
    out->args[0] = 1;
    return 0;
}
static int ofnode_read_u64_array(int node, const char *prop, u64 *out, size_t sz)
{
    (void)node;
    assert(!strcmp(prop, "apple,dma-range") && sz == 2);
    if (mock_range_rc)
        return mock_range_rc;
    out[0] = mock_range[0];
    out[1] = mock_range[1];
    return 0;
}
static int uclass_get_device_by_ofnode(int id, int node, struct udevice **devp)
{
    (void)id; (void)node;
    *devp = &mock_dart;
    return 0;
}
''' + production + r'''
int main(void)
{
    struct rtkit_helper_priv p;
    struct udevice d = {.priv = &p};

    /* T8112: 32-bit translated IOVA window lies below RAM at 0x800000000. */
    mock_gd.ram_base = 0x800000000ULL;
    mock_gd.ram_top = 0xa00000000ULL;
    mock_range[0] = 0x4000ULL;
    mock_range[1] = 0xffff0000ULL;
    memset(&p, 0, sizeof(p));
    rtkit_helper_read_dma_window(&d);
    assert(p.dma_start == 0 && p.dma_end == 0 && p.dart == &mock_dart && p.dart_sid == 1);

    /* T8122/T8140: DMA window overlaps the low 4 GiB of RAM at 0x10000000000. */
    mock_gd.ram_base = 0x10000000000ULL;
    mock_gd.ram_top = 0x10400000000ULL;
    mock_range[0] = 0x10000004000ULL;
    mock_range[1] = 0xffff0000ULL;
    memset(&p, 0, sizeof(p));
    rtkit_helper_read_dma_window(&d);
    assert(p.dma_start == 0x10000004000ULL && p.dma_end == 0x100ffff4000ULL);

    /* Window entirely above RAM is ignored. */
    mock_range[0] = 0x20000000000ULL;
    mock_range[1] = 0xffff0000ULL;
    memset(&p, 0, sizeof(p));
    rtkit_helper_read_dma_window(&d);
    assert(p.dma_start == 0 && p.dma_end == 0);

    /* Overflowing range is ignored. */
    mock_range[0] = (u64)-0x4000ULL;
    mock_range[1] = 0x8000ULL;
    memset(&p, 0, sizeof(p));
    rtkit_helper_read_dma_window(&d);
    assert(p.dma_start == 0 && p.dma_end == 0);

    return 0;
}
'''
    c, binary = tmp_path / 'dma_window.c', tmp_path / 'dma_window'
    c.write_text(unit)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=undefined', '-fno-sanitize-recover=all',
                    str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_helper_probe_failure_releases_bypass(tmp_path):
    """A failed retained-helper probe must release the DART bypass hold."""
    repo = Path(__file__).resolve().parents[3]
    text = (repo / 'arch/arm/mach-apple/rtkit_helper.c').read_text()
    start = text.index('static int rtkit_helper_probe(')
    production = text[start:text.index('static void rtkit_helper_stop(', start)]
    unit = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef uint32_t u32;
#define BIT(n) (1U << (n))
#define REG_CPU_CTRL 0x0044
#define REG_CPU_CTRL_RUN BIT(4)
#define APPLE_RTKIT_PWR_STATE_ON 0x220
struct mbox_chan { int id; };
struct apple_rtkit { int dummy; };
struct udevice { void *priv; };
struct rtkit_helper_priv {
    void *asc;
    struct mbox_chan chan;
    struct apple_rtkit *rtk;
    struct udevice *dart;
};
static u32 fake_asc[0x20];
static struct udevice fake_dart;
static struct apple_rtkit fake_rtk;
typedef unsigned long fdt_size_t;
#define FDT_ADDR_T_NONE (~0UL)
static int boot_rc, ap_rc, bypass_rc, retained, bypass_retained, released, freed;
static bool j713_mode = true, inv_mode, sram_ok = true;
static fdt_size_t mock_sram_size = 0x100000;
static struct rtkit_helper_priv *dev_get_priv(struct udevice *d) { return d->priv; }
static void *dev_read_addr_ptr(struct udevice *d) { (void)d; return fake_asc; }
static unsigned long dev_read_addr_size_name(struct udevice *d, const char *name,
                                             fdt_size_t *size)
{
    (void)d;
    assert(!strcmp(name, "sram"));
    *size = mock_sram_size;
    return sram_ok ? 0x37ac00000UL : FDT_ADDR_T_NONE;
}
static int mbox_get_by_index(struct udevice *d, int i, struct mbox_chan *c)
{ (void)d; (void)i; c->id = 1; return 0; }
static bool rtkit_helper_uses_dram(struct udevice *d) { (void)d; return j713_mode; }
static bool rtkit_helper_j713_handoff(struct udevice *d) { (void)d; return j713_mode; }
static bool rtkit_helper_inventory_handoff(struct udevice *d) { (void)d; return inv_mode; }
static void rtkit_helper_read_dma_window(struct udevice *d)
{ ((struct rtkit_helper_priv *)d->priv)->dart = &fake_dart; }
static int apple_dart_retain_session(struct udevice *d)
{ assert(d == &fake_dart); retained++; return 0; }
static int apple_dart_retain_bypass(struct udevice *d)
{ assert(d == &fake_dart); bypass_retained++; return bypass_rc; }
static void apple_dart_release_bypass(struct udevice *d)
{ if (d == &fake_dart) released++; }
static u32 readl(void *addr) { return *(volatile u32 *)addr; }
static void writel(u32 v, void *addr) { *(volatile u32 *)addr = v; }
static struct apple_rtkit *apple_rtkit_init(struct mbox_chan *c, void *ck,
                                            void *s, void *d)
{ (void)c; (void)ck; (void)s; (void)d; return &fake_rtk; }
static void shmem_setup(void) {}
static void shmem_destroy(void) {}
static int apple_rtkit_boot_retained_mtp(struct apple_rtkit *r)
{ (void)r; return boot_rc; }
static int apple_rtkit_boot(struct apple_rtkit *r) { (void)r; return boot_rc; }
static int apple_rtkit_set_ap_power(struct apple_rtkit *r, int p)
{ (void)r; (void)p; return ap_rc; }
static void apple_rtkit_free(struct apple_rtkit *r) { assert(r == &fake_rtk); freed++; }
''' + production + r'''
int main(void)
{
    struct rtkit_helper_priv priv;
    struct udevice dev = { .priv = &priv };

    /* Boot failure must stop ASC, free RTKit, and release DART bypass. */
    memset(&priv, 0, sizeof(priv));
    memset(fake_asc, 0, sizeof(fake_asc));
    retained = released = freed = 0;
    boot_rc = -ETIMEDOUT; ap_rc = 0;
    assert(rtkit_helper_probe(&dev) == -ETIMEDOUT);
    assert(!(fake_asc[REG_CPU_CTRL / 4] & REG_CPU_CTRL_RUN));
    assert(retained == 1 && released == 1 && freed == 1 && !priv.rtk);

    /* AP power failure must also release DART bypass. */
    memset(&priv, 0, sizeof(priv));
    memset(fake_asc, 0, sizeof(fake_asc));
    retained = released = freed = 0;
    boot_rc = 0; ap_rc = -EIO;
    assert(rtkit_helper_probe(&dev) == -EIO);
    assert(!(fake_asc[REG_CPU_CTRL / 4] & REG_CPU_CTRL_RUN));
    assert(retained == 1 && released == 1 && freed == 1 && !priv.rtk);

    /* Live inventory handoff checks DART bypass and SRAM before setting RUN. */
    j713_mode = false; inv_mode = true;
    memset(&priv, 0, sizeof(priv));
    memset(fake_asc, 0, sizeof(fake_asc));
    bypass_retained = released = freed = 0;
    bypass_rc = -EINVAL; sram_ok = true; boot_rc = 0; ap_rc = 0;
    assert(rtkit_helper_probe(&dev) == -EINVAL);
    assert(!(fake_asc[REG_CPU_CTRL / 4] & REG_CPU_CTRL_RUN));
    assert(bypass_retained == 1 && released == 1 && !freed && !priv.rtk);

    memset(&priv, 0, sizeof(priv));
    memset(fake_asc, 0, sizeof(fake_asc));
    bypass_retained = released = freed = 0;
    bypass_rc = 0; sram_ok = false;
    assert(rtkit_helper_probe(&dev) == -EINVAL);
    assert(!(fake_asc[REG_CPU_CTRL / 4] & REG_CPU_CTRL_RUN));
    assert(bypass_retained == 1 && released == 1 && !freed && !priv.rtk);

    memset(&priv, 0, sizeof(priv));
    memset(fake_asc, 0, sizeof(fake_asc));
    bypass_retained = released = freed = 0;
    bypass_rc = 0; sram_ok = true; mock_sram_size = 0;
    assert(rtkit_helper_probe(&dev) == -EINVAL);
    assert(!(fake_asc[REG_CPU_CTRL / 4] & REG_CPU_CTRL_RUN));
    assert(bypass_retained == 1 && released == 1 && !freed && !priv.rtk);

    /* Boot failure after pre-check stops ASC and releases DART bypass. */
    memset(&priv, 0, sizeof(priv));
    memset(fake_asc, 0, sizeof(fake_asc));
    bypass_retained = released = freed = 0;
    mock_sram_size = 0x100000; boot_rc = -ETIMEDOUT;
    assert(rtkit_helper_probe(&dev) == -ETIMEDOUT);
    assert(!(fake_asc[REG_CPU_CTRL / 4] & REG_CPU_CTRL_RUN));
    assert(bypass_retained == 1 && released == 1 && freed == 1 && !priv.rtk);

    /* Valid inventory handoff succeeds with RUN set and bypass retained. */
    memset(&priv, 0, sizeof(priv));
    memset(fake_asc, 0, sizeof(fake_asc));
    bypass_retained = released = freed = 0;
    boot_rc = 0; ap_rc = 0;
    assert(rtkit_helper_probe(&dev) == 0);
    assert(fake_asc[REG_CPU_CTRL / 4] & REG_CPU_CTRL_RUN);
    assert(bypass_retained == 1 && !released && !freed && priv.rtk == &fake_rtk);

    return 0;
}
'''
    c, binary = tmp_path / 'probe_fail.c', tmp_path / 'probe_fail'
    c.write_text(unit)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=undefined', '-fno-sanitize-recover=all',
                    str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_mtp_keyboard_enabled_by_dt(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    text = (repo / 'arch/arm/mach-apple/board.c').read_text()
    start = text.index('static bool apple_mtp_keyboard_enabled(void)')
    end = text.index('\n}', start) + 2
    production = text[start:end]

    unit = r'''
#include <assert.h>
#include <stdbool.h>
#include <string.h>

typedef int ofnode;
static bool mtp_present, mtp_enabled, mtp_allowed, input_valid, live = true;
static bool apple_rtkit_helper_live(ofnode n) { return n == 1 && live; }

static bool ofnode_valid(ofnode n) { return n > 0; }
static bool ofnode_is_enabled(ofnode n) { return n == 1 && mtp_enabled; }
static bool apple_rtkit_helper_allowed(ofnode n) { return n == 1 && mtp_allowed; }
static ofnode apple_mtp_input(ofnode n) { return (n == 1 && input_valid) ? 2 : 0; }

#define ofnode_for_each_compatible_node(node, compat) \
    for ((node) = (mtp_present && !strcmp((compat), "apple,mtp")) ? 1 : 0; \
         (node); (node) = 0)
''' + production + r'''
int main(void)
{
    /* Enabled, allowed helper wired to enabled keyboard transport -> true. */
    mtp_present = true; mtp_enabled = true; mtp_allowed = true; input_valid = true;
    assert(apple_mtp_keyboard_enabled());
    live = false;
    assert(!apple_mtp_keyboard_enabled());
    live = true;

    /* Desktop with disabled MTP (e.g. T6050/T6040/T8132 desktop) -> false. */
    mtp_present = true; mtp_enabled = false; mtp_allowed = true; input_valid = true;
    assert(!apple_mtp_keyboard_enabled());

    /* Disallowed helper (OS-owned / halted handoff) -> false. */
    mtp_present = true; mtp_enabled = true; mtp_allowed = false; input_valid = true;
    assert(!apple_mtp_keyboard_enabled());

    /* Enabled helper without an enabled DockChannel keyboard child -> false. */
    mtp_present = true; mtp_enabled = true; mtp_allowed = true; input_valid = false;
    assert(!apple_mtp_keyboard_enabled());

    /* No apple,mtp node at all (e.g. T8152) -> false. */
    mtp_present = false; mtp_enabled = true; mtp_allowed = true; input_valid = true;
    assert(!apple_mtp_keyboard_enabled());

    return 0;
}
'''
    c, binary = tmp_path / 'mtp_kbd_en.c', tmp_path / 'mtp_kbd_en'
    c.write_text(unit)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=undefined', '-fno-sanitize-recover=all',
                    str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
