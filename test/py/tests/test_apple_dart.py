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
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
typedef uint64_t phys_addr_t;
typedef uint64_t phys_size_t;
typedef uint64_t dma_addr_t;

#define BIT(nr) (1ULL << (nr))
#define GENMASK(h, l) (((~0ULL) - (1ULL << (l)) + 1) & (~0ULL >> (63 - (h))))
#define FIELD_PREP(mask, val) (((u64)(val) << __builtin_ctzll(mask)) & (mask))
#define SZ_16K (16ULL * 1024ULL)
#define SZ_4G (4ULL * 1024ULL * 1024ULL * 1024ULL)
#define ALIGN(x, a) (((x) + ((a) - 1)) & ~((typeof(x))((a) - 1)))
#define ALIGN_DOWN(x, a) ((x) & ~((typeof(x))((a) - 1)))
#define DIV_ROUND_UP(n, d) (((n) + (d) - 1) / (d))
#define IOMMU_DMA_MAPPING_ERROR (~(dma_addr_t)0)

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

#define dev_err(dev, fmt, ...) ((void)(dev))
#define dsb() ((void)0)

/* MMIO register backing store covering 0x0000..0x2000 (8 KiB). */
#define MMIO_SIZE 0x2000
static u32 mmio_regs[MMIO_SIZE / 4];
static int mmio_oob_writes;
static int mmio_ttbr_writes;
static int mmio_tcr_writes;
static bool mock_tlb_timeout;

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
    if (off >= 0x1000 && off < 0x1400)
        mmio_tcr_writes++;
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

''' + production + r'''

static void reset_mocks(void)
{
    memset(mmio_regs, 0, sizeof(mmio_regs));
    mmio_oob_writes = 0;
    mmio_ttbr_writes = 0;
    mmio_tcr_writes = 0;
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

int main(void)
{
    test_t8110_nsid_validation();
    test_probe_error_cleanup();
    test_map_unmap_bounds();
    test_retain_bypass_remove();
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
