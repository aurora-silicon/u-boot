# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host-check the Apple MMU map used before EFI memory allocation."""
from pathlib import Path
import subprocess


def test_apple_dram_maps(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    source = (repo / 'arch/arm/mach-apple/board.c').read_text()
    start = source.index('static const struct mm_region t8103_io_map')
    end = source.index('struct mm_region *mem_map = apple_mem_map;\n')
    maps = source[start:end + len('struct mm_region *mem_map = apple_mem_map;\n')]
    end = source.index('} apple_fbs __section(".data");\n')
    maps += source[source.rindex('static struct {', 0, end):end] + '} apple_fbs;\n'
    start = source.index('#define APPLE_IO_MAP(map)')
    build = source[start:source.index('/*\n * The boot loader hands over with the MMU off', start)]
    harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef uint64_t u64, fdt_addr_t, fdt_size_t, phys_addr_t, phys_size_t;
#define CONFIG_NR_DRAM_BANKS 32
#define SZ_4K 0x1000ULL
#define SZ_2M 0x200000ULL
#define SZ_256M 0x10000000ULL
#define SZ_512M 0x20000000ULL
#define SZ_1G 0x40000000ULL
#define SZ_2G 0x80000000ULL
#define MT_NORMAL 1
#define MT_NORMAL_NC 2
#define MT_DEVICE_NGNRE 3
#define MT_DEVICE_NGNRNE 4
#define PTE_BLOCK_MEMTYPE(x) (x)
#define PTE_BLOCK_NON_SHARE (1ULL << 10)
#define PTE_BLOCK_INNER_SHARE (1ULL << 11)
#define PTE_BLOCK_PXN (1ULL << 12)
#define PTE_BLOCK_UXN (1ULL << 13)
#define ALIGN_DOWN(x, n) ((x) & ~((n) - 1))
#define ALIGN(x, n) ALIGN_DOWN((x) + (n) - 1, (n))
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define BUILD_BUG_ON(c) _Static_assert(!(c), #c)
struct mm_region { u64 virt, phys, size, attrs; };
static struct { struct { u64 start, size; } bi_dram[CONFIG_NR_DRAM_BANKS]; } board;
static struct { void *unused; typeof(board) *bd; } global = {.bd = &board}, *gd = &global;
static const char *soc;
static bool of_machine_is_compatible(const char *s)
{ return !strcmp(s, soc); }
#define panic(...) abort()
''' + maps + build + r'''
static void check_banks(const char *name, unsigned banks, unsigned framebuffers)
{
    soc = name;
    assert(framebuffers <= APPLE_MAX_FRAMEBUFFERS);
    apple_fbs.count = framebuffers;
    for (unsigned i = 0; i < framebuffers; i++) {
        apple_fbs.fb[i].start = 0x800001234ULL + i * 0x1000000ULL;
        apple_fbs.fb[i].size = 0x12345;
    }
    memset(&board, 0, sizeof(board));
    for (unsigned i = 0; i < banks; i++) {
        board.bi_dram[i].start = 0x800000000ULL + i * 0x10000000ULL + 0x123;
        board.bi_dram[i].size = 0x100000 + i * 0x1000;
    }
    build_mem_map();
    /* Every SoC: its I/O regions, then every bank, then every framebuffer. */
    unsigned slot = 0;
    while ((mem_map[slot].attrs & 7) == MT_DEVICE_NGNRE ||
           (mem_map[slot].attrs & 7) == MT_DEVICE_NGNRNE)
        slot++;
    assert(slot);
    if (!strcmp(soc, "apple,t8132"))
        assert(slot == 8);
    for (unsigned i = 0; i < banks; i++) {
        assert(mem_map[slot + i].phys == ALIGN_DOWN(board.bi_dram[i].start, SZ_4K));
        assert(mem_map[slot + i].virt == mem_map[slot + i].phys);
        assert(mem_map[slot + i].size >= board.bi_dram[i].size + 0x123);
        assert((mem_map[slot + i].attrs & 7) == MT_NORMAL);
    }
    for (unsigned i = 0; i < framebuffers; i++) {
        assert(mem_map[slot + banks + i].phys == 0x800001000ULL + i * 0x1000000ULL);
        assert(mem_map[slot + banks + i].size == 0x13000);
        assert((mem_map[slot + banks + i].attrs & 7) == MT_NORMAL_NC);
    }
    unsigned end = slot + banks + framebuffers;
    assert(!mem_map[end].size && !mem_map[end].attrs);
    if (!strcmp(soc, "apple,t8132")) {
        /* Both split ANS BARs and PCIe ECAM must remain mapped as I/O. */
        assert(mem_map[2].phys <= 0x485cc0000 && mem_map[2].phys + mem_map[2].size > 0x4c5ce4910);
        /* The J713 DT config window and both endpoint ranges must be
         * covered, independently of how the map splits its entries. */
        const u64 windows[][2] = {{0x1cb0000000ULL, 0x10000000ULL},
                                {0xb80000000ULL, 0x40000000ULL},
                                {0xbc0000000ULL, 0x20000000ULL},
                                {0x494000000ULL, 0x4000ULL}};
        for (unsigned w = 0; w < sizeof(windows) / sizeof(windows[0]); w++) {
            bool covered = false;
            for (unsigned m = 0; m < slot; m++)
                if (mem_map[m].phys <= windows[w][0] &&
                    mem_map[m].phys + mem_map[m].size >= windows[w][0] + windows[w][1] &&
                    ((mem_map[m].attrs & 7) == MT_DEVICE_NGNRE ||
                     (mem_map[m].attrs & 7) == MT_DEVICE_NGNRNE))
                    covered = true;
            assert(covered);
        }
    }
    if (!strcmp(soc, "apple,t6050")) {
        /* Die 0's PMGR, NVMe and a rear USB port; then the M5 Ultra's die 1: the
         * PMGR and the front ports' USB controllers and DARTs (J775d). */
        const u64 windows[][2] = {{0x280600000ULL, 0x4000ULL},
                                  {0x45dcc0000ULL, 0x10000ULL},
                                  {0x2aa280000ULL, 0x11800ULL},
                                  {0x1cb0000000ULL, 0x10000000ULL},
                                  {0xb80000000ULL, 0x60000000ULL},
                                  {0x4280600000ULL, 0x4000ULL},
                                  {0x4288300000ULL, 0xc000ULL},
                                  {0x42a2280000ULL, 0x11800ULL},
                                  {0x42a2f00000ULL, 0x8c000ULL},
                                  {0x42aa280000ULL, 0x11800ULL},
                                  {0x42aaf00000ULL, 0x8c000ULL}};
        for (unsigned w = 0; w < sizeof(windows) / sizeof(windows[0]); w++) {
            bool covered = false;
            for (unsigned m = 0; m < slot; m++)
                if (mem_map[m].phys <= windows[w][0] &&
                    mem_map[m].phys + mem_map[m].size >= windows[w][0] + windows[w][1])
                    covered = true;
            assert(covered);
        }
    }
    if (!strcmp(soc, "apple,t6032")) {
        /* J575d. Die 0: watchdog, serial, PCIe config space, a rear USB port. Die 1:
         * PMGR, NVMe with its BAR, mailbox and SART, and both USB ports. */
        const u64 windows[][2] = {{0x2a02d4000ULL, 0x4000ULL},
                                  {0x391200000ULL, 0x4000ULL},
                                  {0x580000000ULL, 0x1000000ULL},
                                  {0x702280000ULL, 0xff00ULL},
                                  {0x2292280000ULL, 0xc000ULL},
                                  {0x2349400000ULL, 0x4000ULL},
                                  {0x2349408000ULL, 0x4000ULL},
                                  {0x234dc50000ULL, 0x10000ULL},
                                  {0x234dcc0000ULL, 0x40000ULL},
                                  {0x2702280000ULL, 0xff00ULL},
                                  {0x2702f80000ULL, 0x4000ULL},
                                  {0x2b02280000ULL, 0xff00ULL},
                                  {0x2b02f80000ULL, 0x4000ULL}};
        for (unsigned w = 0; w < sizeof(windows) / sizeof(windows[0]); w++) {
            bool covered = false;
            for (unsigned m = 0; m < slot; m++)
                if (mem_map[m].phys <= windows[w][0] &&
                    mem_map[m].phys + mem_map[m].size >= windows[w][0] + windows[w][1])
                    covered = true;
            assert(covered);
        }
    }
    if (!strcmp(soc, "apple,t8152")) {
        /* DockChannel, WDT, ANS mailbox, SART, NVMe and ANS ASC must be mapped. */
        const u64 windows[][2] = {{0x308128000ULL, 0x8000ULL},
                                  {0x3082b0000ULL, 0x1000ULL},
                                  {0x316010300ULL, 0x80ULL},
                                  {0x321600000ULL, 0x4000ULL},
                                  {0x325c50000ULL, 0xc000ULL},
                                  {0x325cc0000ULL, 0x60000ULL}};
        for (unsigned w = 0; w < sizeof(windows) / sizeof(windows[0]); w++) {
            assert(mem_map[0].phys <= windows[w][0] &&
                   mem_map[0].phys + mem_map[0].size >= windows[w][0] + windows[w][1] &&
                   (mem_map[0].attrs & 7) == MT_DEVICE_NGNRNE);
        }
    }
}
int main(int argc, char **argv)
{
    assert(argc == 4);
    check_banks(argv[1], atoi(argv[2]), atoi(argv[3]));
    return 0;
}
'''
    c = tmp_path / 'apple-map.c'
    c.write_text(harness)
    binary = tmp_path / 'apple-map'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', str(c), '-o', str(binary)], check=True)
    for soc in ('apple,t8103', 'apple,t8112', 'apple,t6000', 'apple,t6002', 'apple,t6020',
                'apple,t6022', 'apple,t8122', 'apple,t6030', 'apple,t6031', 'apple,t6032', 'apple,t8132',
                'apple,t8140', 'apple,t6040', 'apple,t6050', 'apple,t8142', 'apple,t8152'):
        for banks in (1, 2, 12, 16, 24, 32):
            for fb in (0, 1, 2, 4):
                subprocess.run([str(binary), soc, str(banks), str(fb)], check=True)
