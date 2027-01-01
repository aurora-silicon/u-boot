# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host tests for Apple DART bounds, stream validation, and teardown lifetimes."""
from pathlib import Path
import subprocess


def test_apple_dart_bounds_and_lifetimes(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    src = (repo / 'drivers/iommu/apple_dart.c').read_text()
    start = src.index('#define DART_PARAMS2')
    end = src.index('static const struct udevice_id apple_dart_ids[]')
    production = src[start:end]

    harness = r'''
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef uint64_t phys_addr_t;
typedef uint64_t phys_size_t;
typedef uint64_t dma_addr_t;
typedef unsigned long ulong;

#define BIT(nr) (1ULL << (nr))
#define GENMASK(h, l) (((~0ULL) - (1ULL << (l)) + 1) & (~0ULL >> (63 - (h))))
#define GENMASK_ULL(h, l) GENMASK(h, l)
#define FIELD_PREP(mask, val) (((u64)(val) << __builtin_ctzll(mask)) & (mask))
#define FIELD_GET(mask, reg) (((u64)(reg) & (mask)) >> __builtin_ctzll(mask))
#define SZ_16K (16ULL * 1024ULL)
#define SZ_4G (4ULL * 1024ULL * 1024ULL * 1024ULL)
#define ALIGN(x, a) (((x) + ((a) - 1)) & ~((typeof(x))((a) - 1)))
#define ALIGN_DOWN(x, a) ((x) & ~((typeof(x))((a) - 1)))
#define DIV_ROUND_UP(n, d) (((n) + (d) - 1) / (d))
#define IOMMU_DMA_MAPPING_ERROR (~(dma_addr_t)0)
#define LMB_MEM_ALLOC_MAX 3
#define LMB_NOOVERWRITE 1

static inline bool iommu_dma_mapping_error(dma_addr_t addr)
{
    return addr == IOMMU_DMA_MAPPING_ERROR;
}

struct lmb {
    int active;
    phys_addr_t base;
    phys_size_t size;
};

struct udevice {
    void *priv;
    void *driver;
    const char *compat;
    bool active;
    bool retain;
    u32 flags;
};

struct iommu_ops {
    dma_addr_t (*map)(struct udevice *dev, void *addr, size_t size);
    void (*unmap)(struct udevice *dev, dma_addr_t addr, size_t size);
};

static char mock_driver_tag;
#define DM_DRIVER_GET(x) (&mock_driver_tag)

static void *dev_get_priv(struct udevice *dev) { return dev->priv; }
static bool device_active(struct udevice *dev) { return dev->active; }
static bool device_is_compatible(struct udevice *dev, const char *compat)
{
    return dev->compat && strcmp(dev->compat, compat) == 0;
}

#define DM_FLAG_LEAVE_PD_ON BIT(13)
static void dev_or_flags(struct udevice *dev, u32 flags) { dev->flags |= flags; }
static bool dev_read_bool(struct udevice *dev, const char *name)
{
    return !strcmp(name, "apple,retain-translation") && dev->retain;
}

#define APPLE_DART_RETAINED_TABLES 0x8000
void apple_dart_retained_unmap(struct udevice *dev, u32 sid, phys_addr_t paddr, void *tables);
#define min(a, b) ((a) < (b) ? (a) : (b))
#define READ_ONCE(x) (*(volatile typeof(x) *)&(x))
#define WRITE_ONCE(x, v) (*(volatile typeof(x) *)&(x) = (v))
#define CONFIG_NR_DRAM_BANKS 2
#define DECLARE_GLOBAL_DATA_PTR extern int mock_unused
struct bd_info { struct { phys_addr_t start; phys_size_t size; } bi_dram[CONFIG_NR_DRAM_BANKS]; };
static struct bd_info mock_bd;
static struct { struct bd_info *bd; } mock_gd = { &mock_bd }, *gd = &mock_gd;
static phys_addr_t mapped_page;
static void mmu_map_region(phys_addr_t start, u64 size, bool emerg)
{
    assert(size == SZ_16K && !emerg);
    mapped_page = start;
}
static void invalidate_dcache_range(unsigned long start, unsigned long stop)
{
    assert(stop >= start);
}

#define dev_err(dev, fmt, ...) ((void)(dev))
#define dsb() ((void)0)

/* MMIO register backing store covering 0x0000..0x2000 (8 KiB). */
#define MMIO_SIZE 0x2000
static u32 mmio_regs[MMIO_SIZE / 4];
static int mmio_oob_writes;
static int mmio_ttbr_writes;
static int mmio_tcr_writes;
static int mmio_tlb_flushes;
static bool mock_tlb_timeout;
/* Mask of TCR bits rejected by hardware (e.g. DART v2.4 refusing bypass). */
static u32 mock_tcr_reject_mask;
/* If non-zero, TCR write of this exact value is dropped to 0 (rejecting BYPASS_DAPF). */
static u32 mock_tcr_drop_exact;

static void *dev_read_addr_ptr(struct udevice *dev)
{
    (void)dev;
    return mmio_regs;
}

static u32 readl(const void *addr)
{
    uintptr_t off = (uintptr_t)addr - (uintptr_t)mmio_regs;
    assert(off < MMIO_SIZE && (off & 3) == 0);
    return mmio_regs[off / 4];
}

static void writel(u32 val, void *addr)
{
    uintptr_t off = (uintptr_t)addr - (uintptr_t)mmio_regs;
    if (off >= MMIO_SIZE || (off & 3) != 0) {
        mmio_oob_writes++;
        return;
    }
    if (off >= 0x1400 && off < 0x1800)
        mmio_ttbr_writes++;
    if (off >= 0x1000 && off < 0x1400) {
        mmio_tcr_writes++;
        if (mock_tcr_drop_exact && val == mock_tcr_drop_exact)
            val = 0;
        val &= ~mock_tcr_reject_mask;
    }
    if (off == 0x0080 || off == 0x0020)
        mmio_tlb_flushes++;
    mmio_regs[off / 4] = val;
}

#define readl_poll_timeout(addr, val, cond, timeout_us) \
    ({ (void)(timeout_us); (val) = mock_tlb_timeout ? ~0U : 0U; \
       mock_tlb_timeout ? -ETIMEDOUT : ((cond) ? 0 : -ETIMEDOUT); })

static void flush_dcache_range(unsigned long start, unsigned long stop)
{
    assert(stop >= start);
}

/* Mock allocator with fault injection and leak tracking. */
static int alloc_fail_at = -1;
static int alloc_calls;
static int live_allocs;

static void *mock_memalign(size_t align, size_t size)
{
    int idx = alloc_calls++;
    void *ptr = NULL;

    if (idx == alloc_fail_at)
        return NULL;
    if (posix_memalign(&ptr, align, size) != 0)
        return NULL;
    live_allocs++;
    return ptr;
}

static void mock_free(void *ptr)
{
    if (!ptr)
        return;
    live_allocs--;
    free(ptr);
}

#define memalign mock_memalign
#define free mock_free

/* Mock io_lmb tracking setup/teardown and alloc/free. */
static int lmb_active;
static int lmb_add_fail;
static int lmb_alloc_calls;
static int lmb_free_calls;
static phys_addr_t lmb_next_dva;
static phys_addr_t lmb_override_dva;
static phys_addr_t lmb_last_freed_dva;
static phys_size_t lmb_last_freed_size;

static int io_lmb_setup(struct lmb *io_lmb)
{
    memset(io_lmb, 0, sizeof(*io_lmb));
    io_lmb->active = 1;
    lmb_active++;
    return 0;
}

static void io_lmb_teardown(struct lmb *io_lmb)
{
    assert(io_lmb->active == 1);
    io_lmb->active = 0;
    lmb_active--;
}

static int io_lmb_add(struct lmb *io_lmb, phys_addr_t base, phys_size_t size)
{
    if (lmb_add_fail)
        return -1;
    io_lmb->base = base;
    io_lmb->size = size;
    lmb_next_dva = base;
    return 0;
}

static phys_addr_t io_lmb_alloc(struct lmb *io_lmb, phys_size_t size,
                                unsigned long align)
{
    lmb_alloc_calls++;
    if (lmb_override_dva)
        return lmb_override_dva;
    phys_addr_t dva = ALIGN(lmb_next_dva, align);
    if (dva < io_lmb->base || size > io_lmb->size ||
        dva - io_lmb->base > io_lmb->size - size)
        return 0;
    lmb_next_dva = dva + size;
    return dva;
}

static int io_lmb_free(struct lmb *io_lmb, phys_addr_t base, phys_size_t size)
{
    (void)io_lmb;
    lmb_free_calls++;
    lmb_last_freed_dva = base;
    lmb_last_freed_size = size;
    return 0;
}

/* Mock physical page-table backing pool (configurable PA base for OAS tests). */
#define MOCK_PT_BASE 0x100fff00000ULL
#define MOCK_PT_MAX 32
static phys_addr_t mock_pt_base = MOCK_PT_BASE;
static int mock_pt_fail_at = -1;
static void *mock_pt_host[MOCK_PT_MAX];
static int mock_pt_live;
static int mock_pt_next;

static int lmb_alloc_mem(int type, u64 align, phys_addr_t *addr,
                         phys_size_t size, int flags)
{
    (void)type; (void)flags;
    assert(align == SZ_16K && size == SZ_16K);
    if (mock_pt_next >= MOCK_PT_MAX || mock_pt_next == mock_pt_fail_at)
        return -ENOMEM;
    phys_addr_t pa = mock_pt_base + (phys_addr_t)mock_pt_next * SZ_16K;
    if (pa + size - 1 > *addr)
        return -ENOMEM;
    void *ptr = NULL;
    if (posix_memalign(&ptr, SZ_16K, SZ_16K) != 0)
        return -ENOMEM;
    mock_pt_host[mock_pt_next] = ptr;
    mock_pt_next++;
    mock_pt_live++;
    *addr = pa;
    return 0;
}

static long lmb_free(phys_addr_t base, phys_size_t size, int flags)
{
    (void)flags;
    assert(size == SZ_16K && base >= mock_pt_base);
    size_t idx = (base - mock_pt_base) / SZ_16K;
    assert(idx < (size_t)mock_pt_next && mock_pt_host[idx]);
    free(mock_pt_host[idx]);
    mock_pt_host[idx] = NULL;
    mock_pt_live--;
    return 0;
}

static void *map_sysmem(phys_addr_t paddr, unsigned long len)
{
    (void)len;
    assert(paddr >= mock_pt_base);
    size_t idx = (paddr - mock_pt_base) / SZ_16K;
    assert(idx < (size_t)mock_pt_next && mock_pt_host[idx]);
    return mock_pt_host[idx];
}

''' + production + r'''

static void reset_mocks(void)
{
    memset(mmio_regs, 0, sizeof(mmio_regs));
    mmio_oob_writes = 0;
    mmio_ttbr_writes = 0;
    mmio_tcr_writes = 0;
    mmio_tlb_flushes = 0;
    mock_tlb_timeout = false;
    alloc_fail_at = -1;
    alloc_calls = 0;
    live_allocs = 0;
    lmb_active = 0;
    lmb_add_fail = 0;
    lmb_alloc_calls = 0;
    lmb_free_calls = 0;
    lmb_next_dva = 0;
    lmb_override_dva = 0;
    lmb_last_freed_dva = 0;
    lmb_last_freed_size = 0;
    mock_tcr_reject_mask = 0;
    mock_tcr_drop_exact = 0;
    for (int i = 0; i < MOCK_PT_MAX; i++) {
        if (mock_pt_host[i]) {
            free(mock_pt_host[i]);
            mock_pt_host[i] = NULL;
        }
    }
    mock_pt_live = 0;
    mock_pt_next = 0;
    mock_pt_base = MOCK_PT_BASE;
    mock_pt_fail_at = -1;
}

static void test_t8110_nsid_validation(void)
{
    struct apple_dart_priv priv;
    struct udevice dev = {
        .priv = &priv,
        .driver = &mock_driver_tag,
        .compat = "apple,t8110-dart",
        .active = true,
    };

    /* nsid == 0 must fail before touching MMIO or io_lmb. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_T8110_PARAMS4 / 4] = 0;
    assert(apple_dart_probe(&dev) == -EINVAL);
    assert(lmb_active == 0 && live_allocs == 0);
    assert(mmio_tcr_writes == 0 && mmio_ttbr_writes == 0);

    /* nsid == 511 (e.g. dead MMIO 0xffffffff) must fail without clobbering TTBR. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_T8110_PARAMS4 / 4] = 0xffffffffU;
    assert(apple_dart_probe(&dev) == -EINVAL);
    assert(lmb_active == 0 && live_allocs == 0);
    assert(mmio_tcr_writes == 0 && mmio_ttbr_writes == 0 && mmio_oob_writes == 0);

    /* Max valid nsid == 256 must succeed and tear down cleanly. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_T8110_PARAMS4 / 4] = 256;
    assert(apple_dart_probe(&dev) == 0);
    assert(priv.nsid == 256 && live_allocs == 2 && lmb_active == 1);
    assert(mmio_oob_writes == 0);
    assert(apple_dart_remove(&dev) == 0);
    assert(live_allocs == 0 && lmb_active == 0);
    assert(priv.l1 == NULL && priv.l2 == NULL);
}

static void test_probe_error_cleanup(void)
{
    struct apple_dart_priv priv;
    struct udevice dev = {
        .priv = &priv,
        .driver = &mock_driver_tag,
        .compat = "apple,t8103-dart",
        .active = true,
    };

    /* io_lmb_add failure must tear down io_lmb. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    lmb_add_fail = 1;
    assert(apple_dart_probe(&dev) == -EINVAL);
    assert(lmb_active == 0 && live_allocs == 0);

    /* l2 OOM must not dereference NULL and must tear down io_lmb. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    alloc_fail_at = 0;
    assert(apple_dart_probe(&dev) == -ENOMEM);
    assert(lmb_active == 0 && live_allocs == 0 && priv.l2 == NULL);

    /* l1 OOM must free l2 and tear down io_lmb. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    alloc_fail_at = 1;
    assert(apple_dart_probe(&dev) == -ENOMEM);
    assert(lmb_active == 0 && live_allocs == 0);
    assert(priv.l1 == NULL && priv.l2 == NULL);
}

static void test_map_unmap_bounds(void)
{
    struct apple_dart_priv priv;
    struct udevice dev = {
        .priv = &priv,
        .driver = &mock_driver_tag,
        .compat = "apple,t8103-dart",
        .active = true,
    };

    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    assert(apple_dart_probe(&dev) == 0);
    assert(live_allocs == 2 && lmb_active == 1);

    /* Zero-size and wraparound map requests must fail before allocating DVA. */
    assert(apple_dart_ops.map(&dev, (void *)0x800000100ULL, 0) == IOMMU_DMA_MAPPING_ERROR);
    assert(apple_dart_ops.map(&dev, (void *)0x800000100ULL, (size_t)-0x80) == IOMMU_DMA_MAPPING_ERROR);
    assert(apple_dart_ops.map(&dev, (void *)0x800000100ULL, SZ_4G) == IOMMU_DMA_MAPPING_ERROR);
    assert(lmb_alloc_calls == 0);

    /* Out-of-range or misaligned DVA from allocator must fail safely. */
    lmb_override_dva = priv.dvaend;
    assert(apple_dart_ops.map(&dev, (void *)0x800000000ULL, DART_PAGE_SIZE) == IOMMU_DMA_MAPPING_ERROR);
    lmb_override_dva = 0x100000000ULL;
    assert(apple_dart_ops.map(&dev, (void *)0x800000000ULL, DART_PAGE_SIZE) == IOMMU_DMA_MAPPING_ERROR);
    lmb_override_dva = priv.dvabase + 0x100;
    assert(apple_dart_ops.map(&dev, (void *)0x800000000ULL, DART_PAGE_SIZE) == IOMMU_DMA_MAPPING_ERROR);
    assert(lmb_free_calls == 0);
    lmb_override_dva = 0;

    /* Valid unaligned two-page map + unmap round-trip. */
    dma_addr_t mapped = apple_dart_ops.map(&dev, (void *)0x800001234ULL, 0x5000);
    assert(mapped == priv.dvabase + 0x1234);
    assert(priv.l2[1] != DART_L2_INVAL && priv.l2[2] != DART_L2_INVAL);
    assert(priv.l2[3] == DART_L2_INVAL);

    /* Out-of-range / zero / overflowing unmap calls must be ignored safely. */
    apple_dart_ops.unmap(&dev, IOMMU_DMA_MAPPING_ERROR, DART_PAGE_SIZE);
    apple_dart_ops.unmap(&dev, mapped, 0);
    apple_dart_ops.unmap(&dev, 0, DART_PAGE_SIZE);
    apple_dart_ops.unmap(&dev, priv.dvaend, DART_PAGE_SIZE);
    apple_dart_ops.unmap(&dev, priv.dvaend - DART_PAGE_SIZE, 2 * DART_PAGE_SIZE);
    apple_dart_ops.unmap(&dev, 0x10000000000ULL, DART_PAGE_SIZE);
    apple_dart_ops.unmap(&dev, mapped, (size_t)-0x1000);
    assert(lmb_free_calls == 0);
    assert(priv.l2[1] != DART_L2_INVAL && priv.l2[2] != DART_L2_INVAL);

    /* Valid unmap invalidates both L2 entries and frees the aligned DVA range. */
    apple_dart_ops.unmap(&dev, mapped, 0x5000);
    assert(lmb_free_calls == 1);
    assert(lmb_last_freed_dva == priv.dvabase && lmb_last_freed_size == 2 * DART_PAGE_SIZE);
    assert(priv.l2[1] == DART_L2_INVAL && priv.l2[2] == DART_L2_INVAL);

    /* Remove must free l1/l2 and tear down io_lmb. */
    assert(apple_dart_remove(&dev) == 0);
    assert(live_allocs == 0 && lmb_active == 0);
    assert(priv.l1 == NULL && priv.l2 == NULL);
}

static void test_retain_bypass_remove(void)
{
    struct apple_dart_priv priv;
    struct udevice dev = {
        .priv = &priv,
        .driver = &mock_driver_tag,
        .compat = "apple,t8110-dart",
        .active = true,
    };

    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_T8110_PARAMS4 / 4] = 8;
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    assert(apple_dart_probe(&dev) == 0);
    assert(priv.bypass == 1 && live_allocs == 0 && lmb_active == 1);
    assert(mmio_regs[DART_T8110_SID_ENABLE_BASE / 4] == ~0U);
    assert(apple_dart_retain_bypass(&dev) == 0);
    mmio_tcr_writes = 0;
    mmio_ttbr_writes = 0;
    assert(apple_dart_remove(&dev) == 0);
    assert(mmio_tcr_writes == 0 && mmio_ttbr_writes == 0);
    assert(live_allocs == 0 && lmb_active == 0);
}

static void test_v24_bypass_fallback_and_four_level(void)
{
    struct apple_dart_priv priv;
    struct udevice dev = {
        .priv = &priv,
        .driver = &mock_driver_tag,
        .compat = "apple,t8110-dart",
        .active = true,
    };
    phys_addr_t pages[16];

    /* Case 1: hardware rejects BYPASS_DAPF|BYPASS_DART (0x6) but accepts BYPASS_DART (0x2). */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0x2a2a0204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    mock_tcr_drop_exact = DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
    assert(apple_dart_probe(&dev) == 0);
    assert(priv.bypass == 1 && apple_dart_is_bypass(&dev));
    assert(mmio_regs[DART_T8110_TCR_BASE / 4] == DART_T8110_TCR_BYPASS_DART);
    assert(mmio_regs[(DART_T8110_TCR_BASE + 4) / 4] == DART_T8110_TCR_BYPASS_DART);
    assert(apple_dart_map_identity(&dev, 0x100fffe8000ULL, 0x8000) == 0);
    assert(mock_pt_live == 0);
    assert(apple_dart_remove(&dev) == 0);

    /* Case 2: hardware rejects all bypass writes -> falls back to 4-level DART2 translation. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0x2a2a0204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    mock_tcr_reject_mask = DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
    assert(apple_dart_probe(&dev) == 0);
    assert(priv.bypass == 0 && priv.four_level && !apple_dart_is_bypass(&dev));
    assert(mmio_regs[DART_T8110_TCR_BASE / 4] ==
           (DART_T8110_TCR_TRANSLATE_ENABLE | DART_T8110_TCR_FOUR_LEVEL));
    assert(mmio_regs[DART_T8110_TTBR_BASE / 4] ==
           (((MOCK_PT_BASE >> 14) << 2) | DART_T8110_TTBR_VALID));
    assert(mock_pt_live == 1);

    /* Map 32 KiB identity at 0x100fffe8000 (2 pages) and verify L0 -> L1 -> L2 PTEs. */
    assert(apple_dart_map_identity(&dev, 0x100fffe8000ULL, 0x8000) == 0);
    assert(mock_pt_live == 3);
    assert(apple_dart_get_pt_pages(&dev, pages, 16) == 3);
    u64 *l0 = map_sysmem(pages[0], SZ_16K);
    u64 l0e = l0[(0x100fffe8000ULL >> 36) & 0x7ff];
    assert((l0e & DART_T8110_PTE_VALID) &&
           ((l0e & DART_T8110_PTE_PADDR_MASK) << 4) == pages[1]);
    u64 *l1 = map_sysmem(pages[1], SZ_16K);
    u64 l1e = l1[(0x100fffe8000ULL >> 25) & 0x7ff];
    assert((l1e & DART_T8110_PTE_VALID) &&
           ((l1e & DART_T8110_PTE_PADDR_MASK) << 4) == pages[2]);
    u64 *l2 = map_sysmem(pages[2], SZ_16K);
    u64 l2e0 = l2[(0x100fffe8000ULL >> 14) & 0x7ff];
    u64 l2e1 = l2[(0x100fffec000ULL >> 14) & 0x7ff];
    assert(l2e0 == (((0x100fffe8000ULL >> 4) & DART_T8110_PTE_PADDR_MASK) |
                    DART_L2_VALID | (0xfffULL << 40)));
    assert(l2e1 == (((0x100fffec000ULL >> 4) & DART_T8110_PTE_PADDR_MASK) |
                    DART_L2_VALID | (0xfffULL << 40)));

    /* Retain session keeps translated TCR/TTBR and pt_pages intact across remove. */
    assert(apple_dart_retain_bypass(&dev) == -EINVAL);
    assert(apple_dart_retain_session(&dev) == 0);
    mmio_tcr_writes = 0;
    mmio_ttbr_writes = 0;
    assert(apple_dart_remove(&dev) == 0);
    assert(mmio_tcr_writes == 0 && mmio_ttbr_writes == 0 && mock_pt_live == 3);

    /* Non-retained remove tears down and frees all pt_pages cleanly. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0x2a2a0204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    mock_tcr_reject_mask = DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
    assert(apple_dart_probe(&dev) == 0);
    assert(apple_dart_map_identity(&dev, 0x100fffe8000ULL, 0x4000) == 0);
    assert(mock_pt_live == 3);
    assert(apple_dart_remove(&dev) == 0);
    assert(mock_pt_live == 0 && lmb_active == 0);
}

static void test_params3_asymmetric_and_bypass_width(void)
{
    struct apple_dart_priv priv;
    struct udevice dev = {
        .priv = &priv,
        .driver = &mock_driver_tag,
        .compat = "apple,t8110-dart",
        .active = true,
    };

    /* PA=42 (0x2a), VA=36 (0x24) with upper bits in [31:30] and [23:22] set -> 3-level. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0xeae40204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    mock_tcr_reject_mask = DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
    assert(apple_dart_probe(&dev) == 0);
    assert(priv.oas == 42 && priv.ias == 36 && !priv.four_level);
    assert(priv.l1 != NULL && priv.l2 != NULL && priv.l0 == NULL);
    assert(mmio_regs[DART_T8110_TCR_BASE / 4] == DART_T8110_TCR_TRANSLATE_ENABLE);
    assert(apple_dart_remove(&dev) == 0);
    assert(live_allocs == 0 && lmb_active == 0);

    /* PA=38 (0x26), VA=42 (0x2a) with upper bits set -> 4-level, oas=38, ias=42. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0xe6ea0204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    mock_tcr_reject_mask = DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
    /* Default 41-bit mock_pt_base exceeds 38-bit PA cap -> probe fails cleanly. */
    assert(apple_dart_probe(&dev) == -ENOMEM);
    assert(priv.oas == 38 && priv.ias == 42 && priv.four_level);
    assert(lmb_active == 0 && mock_pt_live == 0);

    /* With a 38-bit-safe PT pool base, probe succeeds and enforces 38-bit PA cap. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mock_pt_base = 0x3000000000ULL;
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0xe6ea0204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    mock_tcr_reject_mask = DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
    assert(apple_dart_probe(&dev) == 0);
    assert(priv.oas == 38 && priv.ias == 42 && priv.four_level);
    assert(apple_dart_ops.map(&dev, (void *)(1ULL << 38), DART_PAGE_SIZE) ==
           IOMMU_DMA_MAPPING_ERROR);
    assert(lmb_alloc_calls == 0);
    assert(apple_dart_remove(&dev) == 0);
    assert(mock_pt_live == 0 && lmb_active == 0);

    /* Future >42-bit DART (PA=44, VA=44) succeeds when bypass is accepted. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0x2c2c0204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    assert(apple_dart_probe(&dev) == 0);
    assert(priv.bypass == 1 && priv.oas == 44 && priv.ias == 44);
    assert(apple_dart_remove(&dev) == 0);
    assert(lmb_active == 0);

    /* Same >42-bit DART fails cleanly with -EINVAL only if bypass is refused. */
    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0x2c2c0204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    mock_tcr_reject_mask = DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
    assert(apple_dart_probe(&dev) == -EINVAL);
    assert(lmb_active == 0 && mock_pt_live == 0);
}

/* A DART other firmware translates through: one empty root entry is ours to use. */
static void test_retained(void)
{
    struct apple_dart_priv priv = {};
    struct udevice dev = {
        .priv = &priv,
        .driver = &mock_driver_tag,
        .compat = "apple,t8110-dart",
        .active = true,
        .retain = true,
    };
    static u32 before[MMIO_SIZE / 4];
    const phys_addr_t pa = 0x1007f800000ULL + 0x200000;
    const size_t size = 0x600000;
    u64 *root, *mid, *leaf, copy[2048];
    void *tables;
    u32 tcr = DART_T8110_TCR_TRANSLATE_ENABLE | DART_T8110_TCR_FOUR_LEVEL;

    reset_mocks();
    /* Entries hold 42-bit addresses, which a host pointer can exceed. */
    root = mmap((void *)0x40000000, SZ_16K + APPLE_DART_RETAINED_TABLES,
                PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(root != MAP_FAILED && !((uintptr_t)root >> 42) && !((uintptr_t)root & (SZ_16K - 1)));
    tables = (void *)root + SZ_16K;
    root[0] = 0x1234401;
    root[17] = 0x5678801;
    memcpy(copy, root, SZ_16K);
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0x2a2a0300U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 57;
    for (int sid = 0; sid < 57; sid++) {
        mmio_regs[(DART_T8110_TCR_BASE + 4 * sid) / 4] = tcr;
        mmio_regs[(DART_T8110_TTBR_BASE + 4 * sid) / 4] =
            (((uintptr_t)root >> DART_T8110_TTBR_SHIFT) << DART_T8110_TTBR_ADDR_SHIFT) |
            DART_T8110_TTBR_VALID;
    }
    mmio_regs[(DART_T8110_TCR_BASE + 4 * 6) / 4] = DART_T8110_TCR_TRANSLATE_ENABLE;
    mmio_regs[(DART_T8110_TCR_BASE + 4 * 7) / 4] = 0;
    memcpy(before, mmio_regs, sizeof(before));

    /* Neither probe nor ordinary use writes a register or a table. */
    assert(!apple_dart_probe(&dev));
    assert(dev.flags & DM_FLAG_LEAVE_PD_ON);
    assert(apple_dart_ops.map(&dev, (void *)pa, SZ_16K) == IOMMU_DMA_MAPPING_ERROR);
    apple_dart_ops.unmap(&dev, SZ_16K, SZ_16K);
    assert(apple_dart_map_identity(&dev, pa, SZ_16K) == -EOPNOTSUPP);
    assert(!memcmp(before, mmio_regs, sizeof(before)));
    assert(!memcmp(copy, root, SZ_16K));

    /* A three-level or idle stream, a missing one, and ranges beyond one table. */
    assert(apple_dart_retained_map(&dev, 6, pa, size, tables) == -EOPNOTSUPP);
    assert(apple_dart_retained_map(&dev, 7, pa, size, tables) == -EOPNOTSUPP);
    assert(apple_dart_retained_map(&dev, 57, pa, size, tables) == -EOPNOTSUPP);
    assert(apple_dart_retained_map(&dev, 4, pa, 0, tables) == -EINVAL);
    assert(apple_dart_retained_map(&dev, 4, pa + 0x1000, size, tables) == -EINVAL);
    assert(apple_dart_retained_map(&dev, 4, pa, size + SZ_16K, tables) == -EINVAL);
    /* The firmware's own entry stays. */
    root[16] = 0x9999c01;
    assert(apple_dart_retained_map(&dev, 4, pa, size, tables) == -EBUSY);
    assert(root[16] == 0x9999c01);
    root[16] = 0;
    assert(!mmio_tlb_flushes && !memcmp(copy, root, SZ_16K));

    assert(!apple_dart_retained_map(&dev, 4, pa, size, tables));
    assert(mapped_page == (uintptr_t)root);
    assert(mmio_tlb_flushes == 1);
    assert(FIELD_GET(DART_T8110_TLB_CMD_STREAM, mmio_regs[DART_T8110_TLB_CMD / 4]) == 4);
    /* Walk it as the hardware does. */
    mid = (void *)(uintptr_t)((root[pa >> 36] & DART_T8110_PTE_PADDR_MASK) <<
                              DART_T8110_PTE_PADDR_SHIFT);
    assert(mid == tables && (root[pa >> 36] & DART_T8110_PTE_VALID));
    leaf = (void *)(uintptr_t)((mid[(pa >> 25) & 0x7ff] & DART_T8110_PTE_PADDR_MASK) <<
                               DART_T8110_PTE_PADDR_SHIFT);
    assert(mid[(pa >> 25) & 0x7ff] & DART_T8110_PTE_VALID);
    for (u64 a = pa & ~0x1ffffffULL, end = a + 0x2000000; a < end; a += SZ_16K) {
        u64 pte = leaf[(a >> 14) & 0x7ff];

        if (a < pa || a >= pa + size) {
            assert(!pte);
            continue;
        }
        assert((pte & DART_T8110_PTE_PADDR_MASK) << DART_T8110_PTE_PADDR_SHIFT == a);
        /* Whole page, readable, writable, not cached. */
        assert((pte & ~DART_T8110_PTE_PADDR_MASK) == 0x000fff0000000003ULL);
    }
    /* Nothing else moved. */
    for (int i = 0; i < 2048; i++)
        assert(i == 16 || root[i] == copy[i]);
    mmio_regs[DART_T8110_TLB_CMD / 4] = before[DART_T8110_TLB_CMD / 4];
    assert(!memcmp(before, mmio_regs, sizeof(before)));

    /* Removal for the OS leaves it all in place. */
    assert(!apple_dart_remove(&dev));
    assert(!memcmp(before, mmio_regs, sizeof(before)) && root[16]);

    /* Only our own entry is taken back. */
    apple_dart_retained_unmap(&dev, 4, pa, root);
    assert(root[16]);
    apple_dart_retained_unmap(&dev, 4, pa, tables);
    assert(!memcmp(copy, root, SZ_16K));

    mock_tlb_timeout = true;
    assert(apple_dart_retained_map(&dev, 4, pa, size, tables) == -ETIMEDOUT);
    assert(!memcmp(copy, root, SZ_16K));
    mock_tlb_timeout = false;

    /* A root U-Boot already maps as RAM is not mapped again. */
    mapped_page = 0;
    mock_bd.bi_dram[0].start = (uintptr_t)root;
    mock_bd.bi_dram[0].size = SZ_16K;
    assert(!apple_dart_retained_map(&dev, 4, pa, size, tables) && !mapped_page);
    memset(&mock_bd, 0, sizeof(mock_bd));
    munmap(root, SZ_16K + APPLE_DART_RETAINED_TABLES);
}

static void test_four_level_iommu_ops_and_rollback(void)
{
    struct apple_dart_priv priv;
    struct udevice dev = {
        .priv = &priv,
        .driver = &mock_driver_tag,
        .compat = "apple,t8110-dart",
        .active = true,
    };
    phys_addr_t pages[16];

    reset_mocks();
    memset(&priv, 0, sizeof(priv));
    mmio_regs[DART_PARAMS2 / 4] = DART_PARAMS2_BYPASS_SUPPORT;
    mmio_regs[DART_T8110_PARAMS3 / 4] = 0x2a2a0204U;
    mmio_regs[DART_T8110_PARAMS4 / 4] = 16;
    mock_tcr_reject_mask = DART_T8110_TCR_BYPASS_DAPF | DART_T8110_TCR_BYPASS_DART;
    assert(apple_dart_probe(&dev) == 0);
    assert(priv.four_level && priv.l0 && !priv.l2 && !priv.bypass);

    /* Standard iommu_ops map/unmap works on a 4-level DART (e.g. xHCI DMA). */
    mmio_tlb_flushes = 0;
    dma_addr_t mapped = apple_dart_ops.map(&dev, (void *)0x10080001234ULL, 0x5000);
    assert(mapped == priv.dvabase + 0x1234);
    assert(mmio_tlb_flushes == 16);
    assert(apple_dart_get_pt_pages(&dev, pages, 16) == 3);

    u64 *l0 = map_sysmem(pages[0], SZ_16K);
    u64 *l1 = map_sysmem(pages[1], SZ_16K);
    u64 *l2 = map_sysmem(pages[2], SZ_16K);
    assert((l0[0] & DART_T8110_PTE_VALID) &&
           ((l0[0] & DART_T8110_PTE_PADDR_MASK) << 4) == pages[1]);
    assert((l1[0] & DART_T8110_PTE_VALID) &&
           ((l1[0] & DART_T8110_PTE_PADDR_MASK) << 4) == pages[2]);
    assert(l2[1] == (((0x10080000000ULL >> 4) & DART_T8110_PTE_PADDR_MASK) |
                     DART_L2_VALID | (0xfffULL << 40)));
    assert(l2[2] == (((0x10080004000ULL >> 4) & DART_T8110_PTE_PADDR_MASK) |
                     DART_L2_VALID | (0xfffULL << 40)));
    assert(l2[3] == DART_L2_INVAL);

    /* Unmap clears both 4-level leaf PTEs, flushes TLB, and frees DVA. */
    mmio_tlb_flushes = 0;
    apple_dart_ops.unmap(&dev, mapped, 0x5000);
    assert(mmio_tlb_flushes == 16);
    assert(lmb_free_calls == 1);
    assert(lmb_last_freed_dva == priv.dvabase &&
           lmb_last_freed_size == 2 * DART_PAGE_SIZE);
    assert(l2[1] == DART_L2_INVAL && l2[2] == DART_L2_INVAL);

    /* TLB timeout during 4-level map clears PTEs and keeps DVA reserved. */
    lmb_free_calls = 0;
    mock_tlb_timeout = true;
    assert(apple_dart_ops.map(&dev, (void *)0x10080008000ULL, DART_PAGE_SIZE) ==
           IOMMU_DMA_MAPPING_ERROR);
    assert(lmb_free_calls == 0);
    assert(l2[3] == DART_L2_INVAL);
    mock_tlb_timeout = false;

    /* Partial OOM in apple_dart_map_identity rolls back earlier leaf PTEs + flushes TLB. */
    /* Next allocations: pt[3]=L1 for 0x100..., pt[4]=L2 for 0x100fe..., pt[5]=FAIL for 0x10100... */
    mock_pt_fail_at = 5;
    mmio_tlb_flushes = 0;
    assert(apple_dart_map_identity(&dev, 0x100ffffc000ULL, 2 * DART_PAGE_SIZE) ==
           -ENOMEM);
    assert(mmio_tlb_flushes == 16);
    assert(apple_dart_get_pt_pages(&dev, pages, 16) == 5);
    u64 *id_l2 = map_sysmem(pages[4], SZ_16K);
    assert(id_l2[(0x100ffffc000ULL >> 14) & 0x7ff] == DART_L2_INVAL);

    /* Partial OOM in apple_dart_map crossing a 32 MiB L2 boundary rolls back + frees DVA. */
    lmb_free_calls = 0;
    lmb_override_dva = 0x1ffc000ULL;
    mmio_tlb_flushes = 0;
    assert(apple_dart_ops.map(&dev, (void *)0x10080000000ULL, 2 * DART_PAGE_SIZE) ==
           IOMMU_DMA_MAPPING_ERROR);
    assert(mmio_tlb_flushes == 16);
    assert(lmb_free_calls == 1);
    assert(lmb_last_freed_dva == 0x1ffc000ULL &&
           lmb_last_freed_size == 2 * DART_PAGE_SIZE);
    assert(l2[(0x1ffc000ULL >> 14) & 0x7ff] == DART_L2_INVAL);
    lmb_override_dva = 0;

    assert(apple_dart_remove(&dev) == 0);
    assert(mock_pt_live == 0 && lmb_active == 0);
}

int main(void)
{
    test_retained();
    test_t8110_nsid_validation();
    test_probe_error_cleanup();
    test_map_unmap_bounds();
    test_retain_bypass_remove();
    test_v24_bypass_fallback_and_four_level();
    test_params3_asymmetric_and_bypass_width();
    test_four_level_iommu_ops_and_rollback();
    return 0;
}
'''

    c_path = tmp_path / 'apple_dart_test.c'
    bin_path = tmp_path / 'apple_dart_test'
    c_path.write_text(harness)
    subprocess.run([
        'cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
        '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
        str(c_path), '-o', str(bin_path),
    ], check=True)
    subprocess.run([str(bin_path)], check=True)
