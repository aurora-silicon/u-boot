# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host-check the maps that arch/arm/mach-apple uses before relocation.

arch_cpu_init() turns the caches on with a map of the SoC's I/O, U-Boot and its
device tree. dram_init() then maps the first DRAM range, or turns the caches
off again if U-Boot or the device tree is outside of it. enable_caches() has to
build new tables in every case.
"""
from pathlib import Path
import subprocess

HARNESS = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
typedef uint64_t u64, phys_addr_t, phys_size_t;
typedef uint8_t u8;
typedef unsigned long ulong;
#define SZ_4K 0x1000UL
#define SZ_256K 0x40000UL
#define MT_NORMAL 1
#define MT_DEVICE_NGNRNE 4
#define PTE_BLOCK_MEMTYPE(x) (x)
#define PTE_BLOCK_INNER_SHARE (1ULL << 11)
#define ALIGN_DOWN(x, n) ((x) & ~((n) - 1))
#define ALIGN(x, n) ALIGN_DOWN((x) + (n) - 1, (n))
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define CONFIG_IS_ENABLED(x) IS_##x
#define IS_SYS_DCACHE_OFF 0
#define IS_SYS_MALLOC_F 1
#define APPLE_MAX_IO_REGIONS 24
#define __section(s)
#define __aligned(n) __attribute__((aligned(n)))
#define max(a, b) ((a) > (b) ? (a) : (b))
struct mm_region { u64 virt, phys, size, attrs; };

static struct global {
	struct { ulong tlb_addr, tlb_size, tlb_fillptr; } arch;
	ulong malloc_base, malloc_limit, ram_base, ram_size;
	const void *fdt_blob;
} *gd;
static char *__image_copy_start;
static struct mm_region apple_mem_map[8], *mem_map = apple_mem_map;
static const struct mm_region soc_io[] = {
	{ .virt = 0x2000, .phys = 0x2000, .size = 0x1000, .attrs = MT_DEVICE_NGNRNE },
	{ .virt = 0x8000, .phys = 0x8000, .size = 0x2000, .attrs = MT_DEVICE_NGNRNE },
};
static bool known_soc = true, cached;
static int builds, final_maps, off;

static const struct mm_region *apple_soc_io_map(int *nio)
{
	*nio = ARRAY_SIZE(soc_io);
	return known_soc ? soc_io : NULL;
}

static ulong fdt_totalsize(const void *fdt) { (void)fdt; return 0x2345; }
static int dcache_status(void) { return cached; }
static void dcache_disable(void) { cached = false; off++; }
static void icache_enable(void) {}
static void dcache_enable(void)
{
	/* As mmu_setup(): tables that are there already are not built again */
	if (!gd->arch.tlb_fillptr) {
		builds++;
		gd->arch.tlb_fillptr = gd->arch.tlb_addr + 1;
	}
	cached = true;
}
static void build_mem_map(void) { mem_map = apple_mem_map; final_maps++; }
static void apple_map_region(int slot, phys_addr_t base, phys_size_t size, u64 attrs);
static void apple_early_map_dram(void);
@CODE@
static bool mapped(ulong start, ulong end)
{
	for (int i = 0; mem_map[i].size; i++)
		if ((mem_map[i].attrs & 7) == MT_NORMAL && mem_map[i].phys <= start &&
		    mem_map[i].phys + mem_map[i].size >= end)
			return true;
	return false;
}

static void start(char *ram, ulong gd_at, ulong fdt_at)
{
	__image_copy_start = ram + 0x10000;
	gd = (struct global *)(ram + gd_at);
	memset(gd, 0, sizeof(*gd));
	gd->malloc_base = (ulong)gd + 0x1000;
	gd->malloc_limit = 0x4000;
	gd->fdt_blob = ram + fdt_at;
	mem_map = apple_mem_map;
	cached = false;
	builds = final_maps = off = 0;
}

int main(void)
{
	char *ram = aligned_alloc(SZ_4K, 0x100000);
	ulong base = (ulong)ram, fdt;

	/* The usual start: I/O, U-Boot up to the malloc() area and the device tree */
	start(ram, 0x40000, 0x80010);
	fdt = (ulong)gd->fdt_blob;
	arch_cpu_init();
	assert(cached && builds == 1 && mem_map == apple_early_map);
	assert(gd->arch.tlb_addr == (ulong)apple_early_tlb && gd->arch.tlb_size == SZ_256K);
	assert(!memcmp(mem_map, soc_io, sizeof(soc_io)));
	assert(mapped(base + 0x10000, gd->malloc_base + gd->malloc_limit));
	assert(mapped(fdt, fdt + 0x2345) && !mapped(base, base + 0x1000));

	/* ... then the first DRAM range, with new tables */
	gd->ram_base = base;
	gd->ram_size = 0x100000;
	apple_early_map_dram();
	assert(cached && builds == 2 && off == 1);
	assert(!memcmp(mem_map, soc_io, sizeof(soc_io)) && mapped(base, base + 0x100000));

	/* ... then the final map */
	enable_caches();
	assert(cached && builds == 3 && off == 2 && final_maps == 1 && mem_map == apple_mem_map);

	/* The device tree is outside the first range: on without the caches */
	start(ram, 0x40000, 0x80010);
	arch_cpu_init();
	gd->ram_base = base;
	gd->ram_size = 0x81000;
	apple_early_map_dram();
	assert(!cached && builds == 1);
	enable_caches();
	assert(cached && builds == 2 && final_maps == 1 && mem_map == apple_mem_map);

	/* An unknown SoC: nothing is touched, build_mem_map() stops later */
	start(ram, 0x40000, 0x80010);
	known_soc = false;
	arch_cpu_init();
	apple_early_map_dram();
	assert(!cached && !builds && !off && mem_map == apple_mem_map);
	return 0;
}
"""


def test_apple_early_caches(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    source = (repo / 'arch/arm/mach-apple/board.c').read_text()
    region = source[source.index('static void apple_map_region('):]
    region = region[:region.index('\n}\n') + 3]
    early = source[source.index('/*\n * The boot loader hands over with the MMU off'):
                   source.index('u64 get_page_table_size(void)')]
    binary = tmp_path / 'early'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-x', 'c', '-',
                    '-o', str(binary)], input=HARNESS.replace('@CODE@', region + early),
                   text=True, check=True)
    subprocess.run([str(binary)], check=True)
