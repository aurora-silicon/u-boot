# SPDX-License-Identifier: GPL-2.0+
"""Host unit tests for Apple NVMe boot/shmem error handling and alignment."""

from pathlib import Path
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[3]
DRIVER_SRC = REPO_ROOT / 'drivers' / 'nvme' / 'nvme_apple.c'

STUB_HEADERS = {
    'dm.h': r"""
#ifndef _STUB_DM_H
#define _STUB_DM_H
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef unsigned long ulong;
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef unsigned long long u64;
typedef unsigned long long fdt_addr_t;
typedef unsigned long long fdt_size_t;
typedef unsigned long long phys_addr_t;
typedef size_t phys_size_t;
typedef unsigned long long fdt64_t;

#define __iomem
#define BIT(nr) (1UL << (nr))
#define GENMASK_ULL(h, l) \
	(((~0ULL) - (1ULL << (l)) + 1) & (~0ULL >> (64 - 1 - (h))))
#define __ALIGN_MASK(x, mask) (((x) + (mask)) & ~(mask))
#define ALIGN(x, a) __ALIGN_MASK((x), (typeof(x))(a) - 1)
#define IS_ALIGNED(x, a) (((x) & ((typeof(x))(a) - 1)) == 0)
#define container_of(ptr, type, member) \
	((type *)((char *)(ptr) - offsetof(type, member)))
#define FDT_ADDR_T_NONE ((fdt_addr_t)-1)
#define FDT_SIZE_T_NONE (-1U)
#define debug(...) ((void)0)
#define UCLASS_NVME 1
#define DM_FLAG_OS_PREPARE 1

typedef struct { int id; } ofnode;

struct udevice;

struct driver {
	const char *name;
	int id;
	const void *of_match;
	size_t priv_auto;
	int (*probe)(struct udevice *dev);
	int (*remove)(struct udevice *dev);
	const void *ops;
	unsigned int flags;
};

struct udevice_id {
	const char *compatible;
	ulong data;
};

struct udevice {
	const char *name;
	const struct driver *driver;
	void *priv;
	ulong driver_data;
};

struct uclass {
	struct udevice *devs;
	size_t count;
};

#define U_BOOT_DRIVER(name) static const struct driver _uboot_drv_##name
#define DM_DRIVER_GET(name) (&_uboot_drv_##name)
#define uclass_foreach_dev(dev, uc) \
	for (size_t _i = 0; _i < (uc)->count && ((dev) = &(uc)->devs[_i], 1); _i++)

static inline void *dev_get_priv(const struct udevice *dev) { return dev->priv; }
static inline ulong dev_get_driver_data(const struct udevice *dev)
{
	return dev->driver_data;
}

int uclass_get(int id, struct uclass **ucp);
void *dev_read_addr_ptr(const struct udevice *dev);
void *dev_read_addr_name_ptr(const struct udevice *dev, const char *name);
void *dev_read_addr_size_name_ptr(const struct udevice *dev, const char *name,
				  fdt_size_t *size);
fdt_addr_t dev_read_addr_index(const struct udevice *dev, int index);
int dev_read_u32(const struct udevice *dev, const char *prop, u32 *out);
ofnode ofnode_get_by_phandle(u32 phandle);
ofnode ofnode_path(const char *path);
bool ofnode_has_property(ofnode node, const char *prop);
void *memalign(size_t alignment, size_t size);
void flush_dcache_range(ulong start, ulong stop);
void panic(const char *fmt, ...);
#endif
""",
    'fdt_support.h': r"""
#ifndef _STUB_FDT_SUPPORT_H
#define _STUB_FDT_SUPPORT_H
#define FDT_ERR_NOTFOUND 1
static inline fdt64_t cpu_to_fdt64(u64 x) { return x; }
static inline int fdt_path_offset(const void *b, const char *p) { (void)b; (void)p; return -1; }
static inline int fdt_address_cells(const void *b, int o) { (void)b; (void)o; return 2; }
static inline int fdt_size_cells(const void *b, int o) { (void)b; (void)o; return 2; }
static inline int fdt_subnode_offset(const void *b, int o, const char *n)
{
	(void)b; (void)o; (void)n; return -1;
}
static inline int fdt_add_subnode(void *b, int o, const char *n)
{
	(void)b; (void)o; (void)n; return -1;
}
static inline int fdt_setprop(void *b, int o, const char *n, const void *v, int l)
{
	(void)b; (void)o; (void)n; (void)v; (void)l; return 0;
}
static inline int fdt_setprop_empty(void *b, int o, const char *n)
{
	(void)b; (void)o; (void)n; return 0;
}
#endif
""",
    'lmb.h': r"""
#ifndef _STUB_LMB_H
#define _STUB_LMB_H
#define LMB_MEM_ALLOC_ANY 0
#define LMB_NOOVERWRITE 1
int lmb_alloc_mem(int type, ulong align, phys_addr_t *addr,
		  phys_size_t size, u32 flags);
int lmb_free(phys_addr_t base, phys_size_t size, u32 flags);
#endif
""",
    'mapmem.h': r"""
#ifndef _STUB_MAPMEM_H
#define _STUB_MAPMEM_H
static inline void *map_sysmem(phys_addr_t paddr, unsigned long len)
{
	(void)len;
	return (void *)(uintptr_t)paddr;
}
#endif
""",
    'asm/arch/nvme_apple.h': r"""
#ifndef _STUB_NVME_APPLE_H
#define _STUB_NVME_APPLE_H
int apple_nvme_fdt_fixup(void *blob);
bool apple_nvme_has_post_m4(void);
#endif
""",
    'mailbox.h': r"""
#ifndef _STUB_MAILBOX_H
#define _STUB_MAILBOX_H
struct mbox_chan { int id; };
struct apple_mbox_msg;
int mbox_get_by_index(struct udevice *dev, int index, struct mbox_chan *chan);
int mbox_send(struct mbox_chan *chan, const void *data);
int mbox_recv(struct mbox_chan *chan, void *data, ulong timeout_us);
#endif
""",
    'nvme.h': r"""
#ifndef _STUB_NVME_H
#define _STUB_NVME_H
enum {
	NVME_ADMIN_Q = 0,
	NVME_IO_Q = 1,
	NVME_Q_NUM = 2,
};
#define NVME_CC_ENABLE (1U << 0)
#define NVME_CSTS_RDY (1U << 0)
#define NVME_CSTS_CFS (1U << 1)
#define NVME_CAP_TIMEOUT(cap) (((cap) >> 24) & 0xff)

struct nvme_bar {
	u64 cap;
	u32 vs;
	u32 intms;
	u32 intmc;
	u32 cc;
	u32 rsvd1;
	u32 csts;
};

struct nvme_dev {
	struct nvme_bar *bar;
	struct udevice *udev;
	u32 page_size;
	u32 max_q_depth;
	u32 max_ns_id;
	u32 qreg_shift;
	bool keep_cc_fields;
	u32 aq_depth;
	char vendor[16];
};

struct nvme_queue {
	struct nvme_dev *dev;
	u16 qid;
	u16 q_depth;
	u16 sq_tail;
	void *sq_cmds;
	void *cqes;
};

struct nvme_common_command {
	u8 opcode;
	u64 prp1;
	u64 prp2;
};

struct nvme_rw_command {
	u16 length;
};

struct nvme_command {
	struct nvme_common_command common;
	struct nvme_rw_command rw;
};

struct nvme_ops {
	int (*setup_queue)(struct nvme_queue *nvmeq);
	void (*submit_cmd)(struct nvme_queue *nvmeq, struct nvme_command *cmd);
	void (*complete_cmd)(struct nvme_queue *nvmeq, struct nvme_command *cmd);
	int (*queue_created)(struct nvme_queue *nvmeq);
	int (*poll)(struct nvme_dev *ndev);
	int (*reset_ctrl)(struct nvme_dev *ndev);
};

int nvme_init(struct udevice *dev);
int nvme_retire_io_queues(struct udevice *dev);
int nvme_shutdown(struct udevice *dev);
static inline u64 nvme_readq(void *addr) { return *(volatile u64 *)addr; }
static inline void nvme_writeq(u64 val, void *addr) { *(volatile u64 *)addr = val; }
#endif
""",
    'reset.h': r"""
#ifndef _STUB_RESET_H
#define _STUB_RESET_H
struct reset_ctl_bulk { int count; };
int reset_get_bulk(struct udevice *dev, struct reset_ctl_bulk *bulk);
int reset_assert_bulk(struct reset_ctl_bulk *bulk);
int reset_deassert_bulk(struct reset_ctl_bulk *bulk);
#endif
""",
    'time.h': r"""
#ifndef _STUB_TIME_H
#define _STUB_TIME_H
ulong get_timer(ulong base);
#endif
""",
    'dm/device_compat.h': r"""
#ifndef _STUB_DEVICE_COMPAT_H
#define _STUB_DEVICE_COMPAT_H
#define dev_err(dev, fmt, ...) ((void)(dev))
#define dev_warn(dev, fmt, ...) ((void)(dev))
#endif
""",
    'asm/io.h': r"""
#ifndef _STUB_ASM_IO_H
#define _STUB_ASM_IO_H
static inline u32 readl(const void *addr) { return *(const volatile u32 *)addr; }
static inline void writel(u32 val, void *addr) { *(volatile u32 *)addr = val; }
static inline void setbits_le32(void *addr, u32 set)
{
	writel(readl(addr) | set, addr);
}
#endif
""",
    'asm/arch/rtkit.h': r"""
#ifndef _STUB_RTKIT_H
#define _STUB_RTKIT_H
#define APPLE_RTKIT_PWR_STATE_SLEEP 0x01
#define APPLE_RTKIT_PWR_STATE_QUIESCED 0x10

struct apple_rtkit_buffer {
	void *buffer;
	u64 dva;
	size_t size;
	bool is_mapped;
	int endpoint;
};

typedef int (*apple_rtkit_shmem_setup)(void *cookie,
				       struct apple_rtkit_buffer *buf);
typedef void (*apple_rtkit_shmem_destroy)(void *cookie,
					  struct apple_rtkit_buffer *buf);

struct apple_rtkit;
struct mbox_chan;

struct apple_rtkit *apple_rtkit_init(struct mbox_chan *chan, void *cookie,
				     apple_rtkit_shmem_setup shmem_setup,
				     apple_rtkit_shmem_destroy shmem_destroy);
void apple_rtkit_free(struct apple_rtkit *rtk);
int apple_rtkit_boot(struct apple_rtkit *rtk);
int apple_rtkit_shutdown(struct apple_rtkit *rtk, int pwrstate);
#endif
""",
    'asm/arch/sart.h': r"""
#ifndef _STUB_SART_H
#define _STUB_SART_H
struct apple_sart;
struct apple_sart *sart_init(ofnode node);
void sart_free(struct apple_sart *sart);
bool sart_add_allowed_region(struct apple_sart *sart, void *paddr, size_t sz);
bool sart_remove_allowed_region(struct apple_sart *sart, void *paddr, size_t sz);
#endif
""",
    'linux/apple-mailbox.h': r"""
#ifndef _STUB_APPLE_MAILBOX_H
#define _STUB_APPLE_MAILBOX_H
struct apple_mbox_msg {
	u64 msg0;
	u32 msg1;
};
#endif
""",
    'linux/bitfield.h': r"""
#ifndef _STUB_BITFIELD_H
#define _STUB_BITFIELD_H
#define FIELD_GET(mask, reg) (((reg) & (mask)) >> __builtin_ctzll(mask))
#endif
""",
    'linux/bug.h': r"""
#ifndef _STUB_BUG_H
#define _STUB_BUG_H
#define WARN_ON_ONCE(cond) ((void)(cond))
#endif
""",
    'linux/delay.h': r"""
#ifndef _STUB_DELAY_H
#define _STUB_DELAY_H
static inline void udelay(unsigned long us) { (void)us; }
#endif
""",
    'linux/iopoll.h': r"""
#ifndef _STUB_IOPOLL_H
#define _STUB_IOPOLL_H
#define readl_poll_sleep_timeout(addr, val, cond, sleep_us, timeout_us) \
({ \
	(void)(sleep_us); \
	(void)(timeout_us); \
	(val) = readl(addr); \
	(cond) ? 0 : -ETIMEDOUT; \
})
#endif
""",
    'linux/sizes.h': r"""
#ifndef _STUB_SIZES_H
#define _STUB_SIZES_H
#define SZ_4K 0x00001000UL
#define SZ_16K 0x00004000UL
#endif
""",
}

HARNESS_C = r"""
#include <assert.h>
#include <stdarg.h>

#include DRIVER_C_PATH

struct apple_sart {
	int dummy;
};

struct apple_rtkit {
	void *cookie;
	apple_rtkit_shmem_setup setup;
	apple_rtkit_shmem_destroy destroy;
	struct apple_rtkit_buffer shmem;
};

static uint8_t fake_nvme_regs[0x30000];
static uint8_t fake_nvmmu_regs[0x30000];
static uint8_t fake_asc_regs[0x100];
static void *mock_nvme_ptr;
static void *mock_nvmmu_ptr;
static void *mock_asc_ptr;
static fdt_size_t mock_nvme_size;
static fdt_size_t mock_nvmmu_size;
static fdt_size_t mock_asc_size;
static fdt_addr_t mock_reg2_addr;
static int sart_add_calls;
static size_t sart_last_add_size;
static void *sart_last_add_paddr;
static int sart_remove_calls;
static size_t sart_last_remove_size;
static void *sart_last_remove_paddr;
static int sart_free_calls;
static int rtk_free_calls;
static int rtk_shutdown_calls;
static int rtk_shutdown_last_state;
static int nvme_shutdown_calls;
static int reset_assert_calls;
static int reset_deassert_calls;
static int lmb_alloc_calls;
static int memalign_calls;
static int rtk_init_fail;
static int rtk_boot_ret;
static int nvme_init_ret;
static bool nvme_init_alloc_tcb;
static bool nvme_init_enable_ctrl;
static void *lmb_backing;

void *memalign(size_t alignment, size_t size)
{
	void *p = NULL;

	memalign_calls++;
	if (size == 0)
		return NULL;
	if (posix_memalign(&p, alignment, size) != 0)
		return NULL;
	return p;
}

void flush_dcache_range(ulong start, ulong stop)
{
	(void)start;
	(void)stop;
}

void panic(const char *fmt, ...)
{
	(void)fmt;
	abort();
}

int uclass_get(int id, struct uclass **ucp)
{
	(void)id;
	(void)ucp;
	return -ENOENT;
}

void *dev_read_addr_ptr(const struct udevice *dev)
{
	(void)dev;
	return fake_nvme_regs;
}

void *dev_read_addr_name_ptr(const struct udevice *dev, const char *name)
{
	(void)dev;
	if (!strcmp(name, "nvme"))
		return mock_nvme_ptr;
	if (!strcmp(name, "nvmmu"))
		return mock_nvmmu_ptr;
	if (!strcmp(name, "ans"))
		return mock_asc_ptr;
	return NULL;
}

void *dev_read_addr_size_name_ptr(const struct udevice *dev, const char *name,
				  fdt_size_t *size)
{
	(void)dev;
	if (!strcmp(name, "nvme")) {
		if (!mock_nvme_ptr) {
			*size = FDT_SIZE_T_NONE;
			return NULL;
		}
		*size = mock_nvme_size;
		return mock_nvme_ptr;
	}
	if (!strcmp(name, "nvmmu")) {
		if (!mock_nvmmu_ptr) {
			*size = FDT_SIZE_T_NONE;
			return NULL;
		}
		*size = mock_nvmmu_size;
		return mock_nvmmu_ptr;
	}
	if (!strcmp(name, "ans")) {
		if (!mock_asc_ptr) {
			*size = FDT_SIZE_T_NONE;
			return NULL;
		}
		*size = mock_asc_size;
		return mock_asc_ptr;
	}
	*size = FDT_SIZE_T_NONE;
	return NULL;
}

fdt_addr_t dev_read_addr_index(const struct udevice *dev, int index)
{
	(void)dev;
	if (index == 1)
		return (fdt_addr_t)(uintptr_t)mock_asc_ptr;
	if (index == 2)
		return mock_reg2_addr;
	return FDT_ADDR_T_NONE;
}

int dev_read_u32(const struct udevice *dev, const char *prop, u32 *out)
{
	(void)dev;
	(void)prop;
	*out = 1;
	return 0;
}

ofnode ofnode_get_by_phandle(u32 phandle)
{
	ofnode n = { (int)phandle };

	return n;
}

ofnode ofnode_path(const char *path)
{
	ofnode n = { 0 };

	(void)path;
	return n;
}

bool ofnode_has_property(ofnode node, const char *prop)
{
	(void)node;
	(void)prop;
	return false;
}

int lmb_alloc_mem(int type, ulong align, phys_addr_t *addr,
		  phys_size_t size, u32 flags)
{
	void *p = NULL;

	(void)type;
	(void)flags;
	lmb_alloc_calls++;
	if (size == 0)
		return -ENOMEM;
	if (posix_memalign(&p, align, size) != 0)
		return -ENOMEM;
	lmb_backing = p;
	*addr = (phys_addr_t)(uintptr_t)p;
	return 0;
}

int lmb_free(phys_addr_t base, phys_size_t size, u32 flags)
{
	(void)size;
	(void)flags;
	free((void *)(uintptr_t)base);
	lmb_backing = NULL;
	return 0;
}

int mbox_get_by_index(struct udevice *dev, int index, struct mbox_chan *chan)
{
	(void)dev;
	chan->id = index;
	return 0;
}

int mbox_send(struct mbox_chan *chan, const void *data)
{
	(void)chan;
	(void)data;
	return 0;
}

int mbox_recv(struct mbox_chan *chan, void *data, ulong timeout_us)
{
	(void)chan;
	(void)data;
	(void)timeout_us;
	return -EAGAIN;
}

int reset_get_bulk(struct udevice *dev, struct reset_ctl_bulk *bulk)
{
	(void)dev;
	bulk->count = 1;
	return 0;
}

int reset_assert_bulk(struct reset_ctl_bulk *bulk)
{
	(void)bulk;
	reset_assert_calls++;
	return 0;
}

int reset_deassert_bulk(struct reset_ctl_bulk *bulk)
{
	(void)bulk;
	reset_deassert_calls++;
	return 0;
}

ulong get_timer(ulong base)
{
	return base;
}

struct apple_sart *sart_init(ofnode node)
{
	(void)node;
	return calloc(1, sizeof(struct apple_sart));
}

void sart_free(struct apple_sart *sart)
{
	sart_free_calls++;
	free(sart);
}

bool sart_add_allowed_region(struct apple_sart *sart, void *paddr, size_t sz)
{
	(void)sart;
	sart_add_calls++;
	sart_last_add_paddr = paddr;
	sart_last_add_size = sz;
	/* SART requires 4 KiB-aligned base and size. */
	if ((sz & (SZ_4K - 1)) || ((uintptr_t)paddr & (SZ_4K - 1)) || !sz)
		return false;
	return true;
}

bool sart_remove_allowed_region(struct apple_sart *sart, void *paddr, size_t sz)
{
	(void)sart;
	assert(sart_free_calls == 0);
	sart_remove_calls++;
	sart_last_remove_paddr = paddr;
	sart_last_remove_size = sz;
	return paddr == sart_last_add_paddr && sz == sart_last_add_size;
}

struct apple_rtkit *apple_rtkit_init(struct mbox_chan *chan, void *cookie,
				     apple_rtkit_shmem_setup shmem_setup,
				     apple_rtkit_shmem_destroy shmem_destroy)
{
	struct apple_rtkit *rtk;

	(void)chan;
	if (rtk_init_fail)
		return NULL;
	rtk = calloc(1, sizeof(*rtk));
	assert(rtk);
	rtk->cookie = cookie;
	rtk->setup = shmem_setup;
	rtk->destroy = shmem_destroy;
	return rtk;
}

void apple_rtkit_free(struct apple_rtkit *rtk)
{
	rtk_free_calls++;
	if (rtk->destroy && rtk->shmem.buffer)
		rtk->destroy(rtk->cookie, &rtk->shmem);
	free(rtk);
}

int apple_rtkit_boot(struct apple_rtkit *rtk)
{
	if (rtk->setup) {
		memset(&rtk->shmem, 0, sizeof(rtk->shmem));
		rtk->shmem.size = 0x1234;
		assert(rtk->setup(rtk->cookie, &rtk->shmem) == 0);
	}
	return rtk_boot_ret;
}

int apple_rtkit_shutdown(struct apple_rtkit *rtk, int pwrstate)
{
	(void)rtk;
	assert(rtk_free_calls == 0 && sart_free_calls == 0);
	assert((readl(fake_asc_regs + REG_CPU_CTRL) & REG_CPU_CTRL_RUN) != 0);
	rtk_shutdown_calls++;
	rtk_shutdown_last_state = pwrstate;
	return 0;
}

int nvme_init(struct udevice *dev)
{
	struct apple_nvme_priv *priv = dev_get_priv(dev);

	if (nvme_init_alloc_tcb) {
		struct nvme_queue q = { .dev = &priv->ndev, .qid = NVME_ADMIN_Q };

		assert(apple_nvme_setup_queue(&q) == 0);
	}
	if (nvme_init_enable_ctrl) {
		writel(NVME_CC_ENABLE, &priv->ndev.bar->cc);
		writel(NVME_CSTS_RDY, &priv->ndev.bar->csts);
	}
	return nvme_init_ret;
}

int nvme_retire_io_queues(struct udevice *dev)
{
	(void)dev;
	return 0;
}

int nvme_shutdown(struct udevice *dev)
{
	struct apple_nvme_priv *priv = dev_get_priv(dev);

	assert(rtk_shutdown_calls == 0 && rtk_free_calls == 0);
	nvme_shutdown_calls++;
	writel(0, &priv->ndev.bar->cc);
	writel(0, &priv->ndev.bar->csts);
	return 0;
}

static void reset_state(void)
{
	memset(fake_nvme_regs, 0, sizeof(fake_nvme_regs));
	memset(fake_nvmmu_regs, 0, sizeof(fake_nvmmu_regs));
	memset(fake_asc_regs, 0, sizeof(fake_asc_regs));
	mock_nvme_ptr = fake_nvme_regs;
	mock_nvmmu_ptr = fake_nvmmu_regs;
	mock_asc_ptr = fake_asc_regs;
	mock_nvme_size = sizeof(fake_nvme_regs);
	mock_nvmmu_size = sizeof(fake_nvmmu_regs);
	mock_asc_size = 0x4000;
	mock_reg2_addr = FDT_ADDR_T_NONE;
	sart_add_calls = 0;
	sart_last_add_size = 0;
	sart_last_add_paddr = NULL;
	sart_remove_calls = 0;
	sart_last_remove_size = 0;
	sart_last_remove_paddr = NULL;
	sart_free_calls = 0;
	rtk_free_calls = 0;
	rtk_shutdown_calls = 0;
	rtk_shutdown_last_state = 0;
	nvme_shutdown_calls = 0;
	reset_assert_calls = 0;
	reset_deassert_calls = 0;
	lmb_alloc_calls = 0;
	memalign_calls = 0;
	rtk_init_fail = 0;
	rtk_boot_ret = 0;
	nvme_init_ret = 0;
	nvme_init_alloc_tcb = false;
	nvme_init_enable_ctrl = false;
	ans_handoff_nbufs = 0;
	apple_nvme_adopt_failed = false;
	free(lmb_backing);
	lmb_backing = NULL;
}

static void test_shmem_unaligned_and_overflow(void)
{
	struct apple_nvme_priv priv;
	struct apple_rtkit_buffer buf;
	struct apple_sart sart = { 0 };
	void *expected_paddr;

	reset_state();
	memset(&priv, 0, sizeof(priv));
	priv.sart = &sart;

	/* Unaligned OSLOG buffer size must register 16 KiB-aligned size in SART. */
	memset(&buf, 0, sizeof(buf));
	buf.size = 0x1234;
	if (nvme_shmem_setup(&priv, &buf) != 0) {
		fprintf(stderr, "FAIL: nvme_shmem_setup rejected unaligned size "
			"(sart saw 0x%zx)\n", sart_last_add_size);
		exit(1);
	}
	assert(sart_last_add_size == SZ_16K);
	assert(buf.size == 0x1234);
	expected_paddr = buf.buffer;
	nvme_shmem_destroy(&priv, &buf);
	if (sart_remove_calls != 1 || sart_last_remove_paddr != expected_paddr ||
	    sart_last_remove_size != SZ_16K) {
		fprintf(stderr, "FAIL: nvme_shmem_destroy mismatch "
			"(calls=%d paddr=%p/%p size=0x%zx/0x%lx)\n",
			sart_remove_calls, sart_last_remove_paddr, expected_paddr,
			sart_last_remove_size, (unsigned long)SZ_16K);
		exit(1);
	}

	/* Overflow size must be rejected without calling memalign/SART. */
	reset_state();
	memset(&buf, 0, sizeof(buf));
	buf.size = SIZE_MAX - 100;
	if (nvme_shmem_setup(&priv, &buf) == 0 || memalign_calls != 0 || sart_add_calls != 0) {
		fprintf(stderr, "FAIL: nvme_shmem_setup did not reject overflow size "
			"(memalign_calls=%d)\n", memalign_calls);
		exit(1);
	}

	/* Handoff shmem: unaligned size must pass aligned size to SART. */
	reset_state();
	memset(&buf, 0, sizeof(buf));
	buf.size = 0x1234;
	if (nvme_handoff_shmem_setup(&priv, &buf) != 0) {
		fprintf(stderr, "FAIL: nvme_handoff_shmem_setup rejected unaligned size "
			"(sart saw 0x%zx)\n", sart_last_add_size);
		exit(1);
	}
	assert(sart_last_add_size == SZ_16K);
	assert(buf.size == 0x1234);
	assert(ans_handoff_nbufs == 1 && ans_handoff_bufs[0].size == SZ_16K);

	/* Handoff shmem: overflow size must be rejected without lmb_alloc_mem. */
	reset_state();
	memset(&buf, 0, sizeof(buf));
	buf.size = SIZE_MAX - 100;
	if (nvme_handoff_shmem_setup(&priv, &buf) == 0 || lmb_alloc_calls != 0) {
		fprintf(stderr, "FAIL: nvme_handoff_shmem_setup did not reject overflow "
			"(lmb_alloc_calls=%d)\n", lmb_alloc_calls);
		exit(1);
	}
	free(lmb_backing);
	lmb_backing = NULL;
}

static void test_boot_error_cleanup(void)
{
	struct apple_nvme_priv priv;
	struct udevice dev = {
		.name = "nvme@0",
		.priv = &priv,
		.driver_data = (ulong)&apple_nvme_t8103_hw,
	};

	/* 1. apple_rtkit_init failure must stop ASC, free SART, and pulse reset. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	priv.hw = &apple_nvme_t8103_hw;
	priv.base = fake_nvme_regs;
	priv.nvmmu = fake_nvme_regs;
	priv.asc = fake_asc_regs;
	rtk_init_fail = 1;
	assert(apple_nvme_boot(&dev) == -ENOMEM);
	if ((readl(priv.asc + REG_CPU_CTRL) & REG_CPU_CTRL_RUN) ||
	    sart_free_calls != 1 || priv.sart != NULL ||
	    reset_assert_calls != 1 || reset_deassert_calls != 1) {
		fprintf(stderr, "FAIL: boot rtkit_init error left ASC running or leaked SART\n");
		exit(1);
	}

	/* 2. apple_rtkit_boot failure must stop ASC, destroy shmem before SART free, pulse reset. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	priv.hw = &apple_nvme_t8103_hw;
	priv.base = fake_nvme_regs;
	priv.nvmmu = fake_nvme_regs;
	priv.asc = fake_asc_regs;
	rtk_boot_ret = -ETIMEDOUT;
	assert(apple_nvme_boot(&dev) == -ETIMEDOUT);
	if ((readl(priv.asc + REG_CPU_CTRL) & REG_CPU_CTRL_RUN) ||
	    sart_remove_calls != 1 || rtk_free_calls != 1 || priv.rtk != NULL ||
	    sart_free_calls != 1 || priv.sart != NULL ||
	    reset_assert_calls != 1 || reset_deassert_calls != 1) {
		fprintf(stderr, "FAIL: boot rtkit_boot error left ASC running or leaked resources\n");
		exit(1);
	}

	/* 3. ANS_BOOT_STATUS timeout must stop ASC, destroy shmem before SART free, pulse reset. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	priv.hw = &apple_nvme_t8103_hw;
	priv.base = fake_nvme_regs;
	priv.nvmmu = fake_nvme_regs;
	priv.asc = fake_asc_regs;
	assert(apple_nvme_boot(&dev) == -ETIMEDOUT);
	if ((readl(priv.asc + REG_CPU_CTRL) & REG_CPU_CTRL_RUN) ||
	    sart_remove_calls != 1 || rtk_free_calls != 1 || priv.rtk != NULL ||
	    sart_free_calls != 1 || priv.sart != NULL ||
	    reset_assert_calls != 1 || reset_deassert_calls != 1) {
		fprintf(stderr, "FAIL: boot status timeout left ASC running or leaked resources\n");
		exit(1);
	}
}

static void test_wake_rtkit_init_cleanup(void)
{
	struct apple_nvme_priv priv;
	struct udevice dev = {
		.name = "nvme@0",
		.priv = &priv,
		.driver_data = (ulong)&apple_nvme_t6040_hw,
	};

	reset_state();
	memset(&priv, 0, sizeof(priv));
	priv.hw = &apple_nvme_t6040_hw;
	priv.base = fake_nvme_regs;
	priv.nvmmu = fake_nvme_regs;
	priv.asc = fake_asc_regs;
	priv.ndev.bar = (struct nvme_bar *)fake_nvme_regs;
	writel(REG_CPU_CTRL_RUN, priv.asc + REG_CPU_CTRL);
	writel(ANS_BOOT_STATUS_OK, priv.base + ANS_BOOT_STATUS);
	rtk_init_fail = 1;

	assert(apple_nvme_wake(&dev) == -ENOMEM);
	if (sart_free_calls != 1 || priv.sart != NULL) {
		fprintf(stderr, "FAIL: apple_nvme_wake leaked SART on rtkit_init failure\n");
		exit(1);
	}
}

static void test_probe_nvme_init_failure_cleanup(void)
{
	struct apple_nvme_priv priv;
	struct udevice dev = {
		.name = "nvme@0",
		.priv = &priv,
		.driver_data = (ulong)&apple_nvme_t8103_hw,
	};

	/* 1. nvme_init failure after CC.EN/CSTS.RDY: shutdown NVMe & sleep RTKit before cleanup. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	writel(ANS_BOOT_STATUS_OK, fake_nvme_regs + ANS_BOOT_STATUS);
	nvme_init_alloc_tcb = true;
	nvme_init_enable_ctrl = true;
	nvme_init_ret = -EIO;

	assert(apple_nvme_probe(&dev) == -EIO);
	if ((readl(priv.asc + REG_CPU_CTRL) & REG_CPU_CTRL_RUN) ||
	    nvme_shutdown_calls != 1 ||
	    rtk_shutdown_calls != 1 ||
	    rtk_shutdown_last_state != APPLE_RTKIT_PWR_STATE_SLEEP ||
	    sart_remove_calls != 1 ||
	    rtk_free_calls != 1 || priv.rtk != NULL ||
	    sart_free_calls != 1 || priv.sart != NULL ||
	    reset_assert_calls != 1 || reset_deassert_calls != 1 ||
	    priv.tcbs[NVME_ADMIN_Q] != NULL) {
		fprintf(stderr, "FAIL: probe nvme_init failure (CC.EN) did not shut down cleanly\n");
		exit(1);
	}

	/* 2. nvme_init failure before CC.EN/CSTS.RDY: skip nvme_shutdown, still sleep RTKit. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	writel(ANS_BOOT_STATUS_OK, fake_nvme_regs + ANS_BOOT_STATUS);
	nvme_init_alloc_tcb = true;
	nvme_init_enable_ctrl = false;
	nvme_init_ret = -EIO;

	assert(apple_nvme_probe(&dev) == -EIO);
	if ((readl(priv.asc + REG_CPU_CTRL) & REG_CPU_CTRL_RUN) ||
	    nvme_shutdown_calls != 0 ||
	    rtk_shutdown_calls != 1 ||
	    rtk_shutdown_last_state != APPLE_RTKIT_PWR_STATE_SLEEP ||
	    sart_remove_calls != 1 ||
	    rtk_free_calls != 1 || priv.rtk != NULL ||
	    sart_free_calls != 1 || priv.sart != NULL ||
	    reset_assert_calls != 1 || reset_deassert_calls != 1 ||
	    priv.tcbs[NVME_ADMIN_Q] != NULL) {
		fprintf(stderr, "FAIL: probe nvme_init failure (!CC.EN) did not sleep/clean up\n");
		exit(1);
	}
}

static const struct apple_nvme_hw *hw_for_compatible(const char *compat)
{
	for (size_t i = 0; apple_nvme_ids[i].compatible; i++) {
		if (!strcmp(apple_nvme_ids[i].compatible, compat))
			return (const struct apple_nvme_hw *)apple_nvme_ids[i].data;
	}
	return NULL;
}

static void prepare_live_ans(void)
{
	writel(REG_CPU_CTRL_RUN, fake_asc_regs + REG_CPU_CTRL);
	writel(ANS_BOOT_STATUS_OK, fake_nvme_regs + ANS_BOOT_STATUS);
}

static void test_t8132_nvmmu_window_selection(void)
{
	const struct apple_nvme_hw *t8132_hw = hw_for_compatible("apple,t8132-nvme-ans2");
	const struct apple_nvme_hw *t8140_hw = hw_for_compatible("apple,t8140-nvme-ans2");
	const struct apple_nvme_hw *t8142_hw = hw_for_compatible("apple,t8142-nvme-ans2");
	struct apple_nvme_priv priv;
	struct udevice dev = {
		.name = "nvme@4c5cc0000",
		.priv = &priv,
	};

	assert(t8132_hw && t8140_hw && t8142_hw);
	assert(t8132_hw->post_m4 && t8140_hw->post_m4 && t8142_hw->post_m4);
	assert(t8132_hw->max_ns_id == 1 && t8140_hw->max_ns_id == 1 &&
	       t8142_hw->max_ns_id == 1);

	/* 1. Upstream T8132 two-range layout ("nvme" + "ans"): NVMMU uses "nvme". */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = 0x60000;
	mock_nvmmu_ptr = NULL;
	mock_reg2_addr = FDT_ADDR_T_NONE;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == 0);
	assert(priv.base == fake_nvme_regs);
	assert(priv.nvmmu == fake_nvme_regs);
	assert(priv.asc == fake_asc_regs);
	assert(readl(fake_nvme_regs + ANS_NVMMU_NUM) == ANS_MAX_QUEUE_DEPTH - 1);
	assert(readl(fake_nvmmu_regs + ANS_NVMMU_NUM) == 0);

	/* 2. Exact boundary: "nvme" ending right after ANS_NVMMU_TCB_STAT passes. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = ANS_NVMMU_TCB_STAT + sizeof(u32);
	mock_nvmmu_ptr = NULL;
	mock_reg2_addr = FDT_ADDR_T_NONE;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == 0);
	assert(priv.nvmmu == fake_nvme_regs);

	/* 3. Shipping T8132 three-range layout with wide "nvme": prefers "nvme". */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = 0x40000;
	mock_nvmmu_ptr = fake_nvmmu_regs;
	mock_nvmmu_size = 0x60000;
	mock_reg2_addr = (fdt_addr_t)(uintptr_t)fake_asc_regs;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == 0);
	assert(priv.nvmmu == fake_nvme_regs);
	assert(readl(fake_nvme_regs + ANS_NVMMU_NUM) == ANS_MAX_QUEUE_DEPTH - 1);

	/* 4. Short "nvme" (covers LSQ, not NVMMU) + valid "nvmmu": uses "nvmmu". */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = ANS_NVMMU_TCB_STAT;
	mock_nvmmu_ptr = fake_nvmmu_regs;
	mock_nvmmu_size = ANS_NVMMU_TCB_STAT + sizeof(u32);
	mock_reg2_addr = (fdt_addr_t)(uintptr_t)fake_asc_regs;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == 0);
	assert(priv.nvmmu == fake_nvmmu_regs);
	assert(readl(fake_nvmmu_regs + ANS_NVMMU_NUM) == ANS_MAX_QUEUE_DEPTH - 1);
	assert(readl(fake_nvme_regs + ANS_NVMMU_NUM) == 0);

	/* 5. Two-range T8132 with truncated "nvme" (4 bytes short of TCB_STAT): reject. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = ANS_NVMMU_TCB_STAT;
	mock_nvmmu_ptr = NULL;
	mock_reg2_addr = FDT_ADDR_T_NONE;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == -EINVAL);
	assert(!apple_nvme_adopt_failed);

	/* 6. Mismatched 3-range loader fixup with only 2 names ("nvme", "ans"): reject. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = 0x40000;
	mock_nvmmu_ptr = NULL;
	mock_reg2_addr = (fdt_addr_t)(uintptr_t)fake_asc_regs;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == -EINVAL);
	assert(!apple_nvme_adopt_failed);

	/* 7. Truncated "nvme" (below LSQ doorbells), "ans", "nvmmu", or unknown size: reject. */
	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = ANS_IOSQ_DB;
	mock_nvmmu_ptr = fake_nvmmu_regs;
	mock_nvmmu_size = 0x40000;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == -EINVAL);

	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = 0x60000;
	mock_asc_size = REG_CPU_CTRL;
	mock_nvmmu_ptr = NULL;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == -EINVAL);

	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = 0x60000;
	mock_nvmmu_ptr = fake_nvmmu_regs;
	mock_nvmmu_size = ANS_NVMMU_TCB_STAT;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == -EINVAL);

	reset_state();
	memset(&priv, 0, sizeof(priv));
	dev.driver_data = (ulong)t8132_hw;
	mock_nvme_size = FDT_SIZE_T_NONE;
	mock_nvmmu_ptr = NULL;
	prepare_live_ans();
	assert(apple_nvme_probe(&dev) == -EINVAL);

	/* 8. T8140 and T8142 still require a separate "nvmmu" resource. */
	for (int i = 0; i < 2; i++) {
		const struct apple_nvme_hw *hw = i == 0 ? t8140_hw : t8142_hw;

		reset_state();
		memset(&priv, 0, sizeof(priv));
		dev.driver_data = (ulong)hw;
		mock_nvme_size = 0x60000;
		mock_nvmmu_ptr = NULL;
		prepare_live_ans();
		assert(apple_nvme_probe(&dev) == -EINVAL);

		reset_state();
		memset(&priv, 0, sizeof(priv));
		dev.driver_data = (ulong)hw;
		mock_nvme_size = 0x30000;
		mock_nvmmu_ptr = fake_nvmmu_regs;
		mock_nvmmu_size = 0x60000;
		prepare_live_ans();
		assert(apple_nvme_probe(&dev) == 0);
		assert(priv.nvmmu == fake_nvmmu_regs);
		assert(readl(fake_nvmmu_regs + ANS_NVMMU_NUM) == ANS_MAX_QUEUE_DEPTH - 1);
	}
}

int main(void)
{
	test_shmem_unaligned_and_overflow();
	test_boot_error_cleanup();
	test_wake_rtkit_init_cleanup();
	test_probe_nvme_init_failure_cleanup();
	test_t8132_nvmmu_window_selection();
	return 0;
}
"""


def test_apple_nvme_boot_and_shmem(tmp_path):
    """Compile nvme_apple.c with ASan/UBSan and verify boot and shmem paths."""
    inc_dir = tmp_path / 'include'
    for rel_path, content in STUB_HEADERS.items():
        header = inc_dir / rel_path
        header.parent.mkdir(parents=True, exist_ok=True)
        header.write_text(content)

    driver_copy = tmp_path / 'nvme_apple.c'
    driver_copy.write_text(DRIVER_SRC.read_text())

    unit = tmp_path / 'nvme_boot_test.c'
    unit.write_text(HARNESS_C)
    binary = tmp_path / 'nvme_boot_test'

    subprocess.run([
        'cc', '-std=gnu11', '-Wall', '-Wextra', '-Wno-unused-parameter',
        '-Werror', '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
        '-fno-omit-frame-pointer',
        f'-I{inc_dir}',
        f'-DDRIVER_C_PATH="{driver_copy}"',
        str(unit), '-o', str(binary),
    ], check=True)
    subprocess.run([str(binary)], check=True)
