# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host tests for Apple PMGR power-domain and reset error handling and W1C flags."""
from pathlib import Path
import subprocess


def _compile_and_run(tmp_path, extra_main):
    repo = Path(__file__).resolve().parents[3]
    src = (repo / 'drivers/power/domain/apple-pmgr.c').read_text()
    start = src.index('#define APPLE_PMGR_RESET')
    end = src.index('U_BOOT_DRIVER(apple_pmgr)')
    production = src[start:end]

    harness = r'''
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <errno.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint32_t u32;
typedef unsigned int uint;
typedef unsigned long ulong;

#define BIT(nr) (1UL << (nr))
#define GENMASK(h, l) (((~0UL) - (1UL << (l)) + 1) & (~0UL >> (63 - (h))))
#define FIELD_PREP(mask, val) (((ulong)(val) << __builtin_ctzl(mask)) & (mask))
#define FIELD_GET(mask, reg) (((ulong)(reg) & (mask)) >> __builtin_ctzl(mask))

#define MAX_ERRNO 4095
#define IS_ERR_VALUE(x) ((unsigned long)(void *)(x) >= (unsigned long)-MAX_ERRNO)
static inline void *ERR_PTR(long error) { return (void *)error; }
static inline long PTR_ERR(const void *ptr) { return (long)ptr; }
static inline bool IS_ERR(const void *ptr) { return IS_ERR_VALUE((unsigned long)ptr); }
static inline bool IS_ERR_OR_NULL(const void *ptr) { return !ptr || IS_ERR(ptr); }

#define UCLASS_RESET 1
#define UCLASS_POWER_DOMAIN 2

struct ofnode { int id; };
struct ofnode_phandle_args { int args_count; };
struct regmap { int id; };

struct driver {
    const char *name;
    int id;
    const void *ops;
};

struct udevice {
    struct udevice *parent;
    void *priv;
    struct ofnode node;
};

struct udevice_id {
    const char *compatible;
};

struct reset_ctl {
    struct udevice *dev;
};

struct reset_ops {
    int (*of_xlate)(struct reset_ctl *reset_ctl, struct ofnode_phandle_args *args);
    int (*rst_assert)(struct reset_ctl *reset_ctl);
    int (*rst_deassert)(struct reset_ctl *reset_ctl);
};

struct power_domain {
    struct udevice *dev;
};

struct power_domain_ops {
    int (*on)(struct power_domain *power_domain);
    int (*of_xlate)(struct power_domain *power_domain, struct ofnode_phandle_args *args);
};

static inline void *dev_get_priv(const struct udevice *dev) { return dev->priv; }
static inline struct ofnode dev_ofnode(const struct udevice *dev) { return dev->node; }

#define debug(...) do { } while (0)

static char last_err_msg[256];
static int err_log_count;
static void dev_err(struct udevice *dev, const char *fmt, ...)
{
    va_list ap;

    (void)dev;
    err_log_count++;
    va_start(ap, fmt);
    vsnprintf(last_err_msg, sizeof(last_err_msg), fmt, ap);
    va_end(ap);
}

/* Mock hardware + regmap state */
#define MAX_WRITES 16
static uint hw_reg;
static uint write_log[MAX_WRITES];
static uint write_mask_log[MAX_WRITES];
static uint write_val_log[MAX_WRITES];
static int write_count;
static int read_count;
static int fail_read_at = -1;
static int fail_read_err = -EIO;
static int fail_update_at = -1;
static int fail_update_err = -EIO;
static int update_calls;
static bool auto_complete_ps;
static int poll_complete_after = -1;
static unsigned long fake_timer_ms;

static int mock_pd_on_ret;
static struct regmap *mock_syscon_regmap;
static int mock_read_u32_ret;
static u32 mock_read_u32_val;
static int mock_bind_ret;
static int bind_calls;
static struct udevice *reset_parent;

static void reset_mocks(void)
{
    hw_reg = 0;
    write_count = 0;
    read_count = 0;
    fail_read_at = -1;
    fail_read_err = -EIO;
    fail_update_at = -1;
    fail_update_err = -EIO;
    update_calls = 0;
    auto_complete_ps = false;
    poll_complete_after = -1;
    fake_timer_ms = 0;
    last_err_msg[0] = '\0';
    err_log_count = 0;
    mock_pd_on_ret = 0;
    mock_syscon_regmap = NULL;
    mock_read_u32_ret = 0;
    mock_read_u32_val = 0x100;
    mock_bind_ret = 0;
    bind_calls = 0;
    reset_parent = NULL;
    memset(write_log, 0, sizeof(write_log));
    memset(write_mask_log, 0, sizeof(write_mask_log));
    memset(write_val_log, 0, sizeof(write_val_log));
}

static unsigned long get_timer(unsigned long base)
{
    return fake_timer_ms - base;
}

static void udelay(unsigned long us)
{
    (void)us;
    fake_timer_ms += 2;
}

static int regmap_read(struct regmap *map, uint offset, uint *valp)
{
    assert(map != NULL);
    (void)offset;
    read_count++;
    if (fail_read_at >= 0 && read_count == fail_read_at)
        return fail_read_err;
    if (poll_complete_after >= 0 && read_count >= poll_complete_after) {
        uint target = hw_reg & 0xfU;
        hw_reg = (hw_reg & ~0xf0U) | (target << 4);
    }
    *valp = hw_reg;
    return 0;
}

/*
 * Models real U-Boot regmap_update_bits() + Apple PMGR W1C bits 8 and 9:
 * writing 1 to bits 8/9 clears them in hardware; writing 0 preserves them.
 */
static int regmap_update_bits(struct regmap *map, uint offset, uint mask, uint val)
{
    uint reg, next;

    assert(map != NULL);
    (void)offset;
    update_calls++;
    if (fail_update_at >= 0 && update_calls == fail_update_at)
        return fail_update_err;

    reg = hw_reg;
    next = (reg & ~mask) | (val & mask);

    assert(write_count < MAX_WRITES);
    write_log[write_count] = next;
    write_mask_log[write_count] = mask;
    write_val_log[write_count] = val;
    write_count++;

    /* W1C semantics on bits 8 & 9 (APPLE_PMGR_WAS_PWRGATED | APPLE_PMGR_WAS_CLKGATED) */
    uint w1c = (1U << 8) | (1U << 9);
    uint preserved_w1c = (hw_reg & w1c) & ~(next & w1c);
    hw_reg = (next & ~w1c) | preserved_w1c;

    if (auto_complete_ps) {
        uint target = hw_reg & 0xfU;
        hw_reg = (hw_reg & ~0xf0U) | (target << 4);
    }
    return 0;
}

#define regmap_read_poll_timeout(map, addr, val, cond, sleep_us, timeout_ms) \
({ \
    unsigned long __start = get_timer(0); \
    int __ret; \
    for (;;) { \
        __ret = regmap_read((map), (addr), &(val)); \
        if (__ret) \
            break; \
        if (cond) \
            break; \
        if ((timeout_ms) && get_timer(__start) > (timeout_ms)) { \
            __ret = regmap_read((map), (addr), &(val)); \
            break; \
        } \
        if ((sleep_us)) \
            udelay((sleep_us)); \
    } \
    __ret ? __ret : ((cond) ? 0 : -ETIMEDOUT); \
})

static int dev_power_domain_on(struct udevice *dev)
{
    (void)dev;
    return mock_pd_on_ret;
}

static struct regmap *syscon_get_regmap(struct udevice *dev)
{
    (void)dev;
    return mock_syscon_regmap;
}

static int dev_read_u32(struct udevice *dev, const char *prop, u32 *outp)
{
    (void)dev;
    assert(strcmp(prop, "reg") == 0);
    if (mock_read_u32_ret < 0)
        return mock_read_u32_ret;
    *outp = mock_read_u32_val;
    return 0;
}

static inline int device_find_first_child_by_uclass(const struct udevice *parent,
                                                     int id, struct udevice **out)
{
    static struct udevice child;

    assert(id == UCLASS_RESET);
    *out = parent == reset_parent ? &child : NULL;
    return *out ? 0 : -ENODEV;
}

static int device_bind(struct udevice *parent, const struct driver *drv,
                       const char *name, void *plat, struct ofnode node,
                       struct udevice **devp)
{
    (void)drv;
    (void)name;
    (void)plat;
    (void)node;
    bind_calls++;
    if (!mock_bind_ret)
        reset_parent = parent;
    if (devp)
        *devp = NULL;
    return mock_bind_ret;
}

''' + production + '''
static void __attribute__((used)) _ref_unused(void)
{
    (void)apple_pmgr_ids;
    (void)apple_pmgr_probe;
}
''' + extra_main

    c_file = tmp_path / 'test_apple_pmgr.c'
    bin_file = tmp_path / 'test_apple_pmgr'
    c_file.write_text(harness)
    subprocess.run(
        [
            'gcc', '-std=gnu11', '-O1', '-g',
            '-Wall', '-Wextra', '-Wno-unused-parameter', '-Werror',
            '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
            str(c_file), '-o', str(bin_file),
        ],
        check=True,
    )
    subprocess.run([str(bin_file)], check=True)


def test_xlate_and_inherited_active_domain(tmp_path):
    _compile_and_run(tmp_path, r'''
int main(void)
{
    struct regmap map = { .id = 1 };
    struct apple_pmgr_priv priv = { .regmap = &map, .offset = 0x100 };
    struct udevice pmgr_dev = { .priv = &priv };
    struct udevice rst_dev = { .parent = &pmgr_dev };
    struct power_domain pd = { .dev = &pmgr_dev };
    struct reset_ctl ctl = { .dev = &rst_dev };
    struct ofnode_phandle_args ok = { .args_count = 0 };
    struct ofnode_phandle_args bad = { .args_count = 1 };

    assert(apple_reset_of_xlate(&ctl, &ok) == 0);
    assert(apple_reset_of_xlate(&ctl, &bad) == -EINVAL);
    assert(apple_pmgr_of_xlate(&pd, &ok) == 0);
    assert(apple_pmgr_of_xlate(&pd, &bad) == -EINVAL);

    /* Inherited active domain with AUTO_ENABLE returns early without writing */
    reset_mocks();
    hw_reg = APPLE_PMGR_AUTO_ENABLE | APPLE_PMGR_FLAGS |
             FIELD_PREP(APPLE_PMGR_PS_TARGET, APPLE_PMGR_PS_ACTIVE);
    assert(apple_pmgr_on(&pd) == 0);
    assert(write_count == 0);
    return 0;
}
''')


def test_reset_propagates_regmap_errors(tmp_path):
    _compile_and_run(tmp_path, r'''
int main(void)
{
    struct regmap map = { .id = 1 };
    struct apple_pmgr_priv priv = { .regmap = &map, .offset = 0x100 };
    struct udevice pmgr_dev = { .priv = &priv };
    struct udevice rst_dev = { .parent = &pmgr_dev };
    struct reset_ctl ctl = { .dev = &rst_dev };

    /* 1. assert: first regmap_update_bits fails -> abort before second write & return error */
    reset_mocks();
    fail_update_at = 1;
    fail_update_err = -ERANGE;
    assert(apple_reset_assert(&ctl) == -ERANGE);
    assert(update_calls == 1);
    assert(write_count == 0);

    /* 2. assert: second regmap_update_bits fails -> propagate error */
    reset_mocks();
    fail_update_at = 2;
    fail_update_err = -EIO;
    assert(apple_reset_assert(&ctl) == -EIO);
    assert(update_calls == 2);
    assert(write_count == 1);

    /* 3. deassert: first regmap_update_bits fails -> abort before second write & return error */
    reset_mocks();
    fail_update_at = 1;
    fail_update_err = -ERANGE;
    assert(apple_reset_deassert(&ctl) == -ERANGE);
    assert(update_calls == 1);
    assert(write_count == 0);

    /* 4. deassert: second regmap_update_bits fails -> propagate error */
    reset_mocks();
    fail_update_at = 2;
    fail_update_err = -EIO;
    assert(apple_reset_deassert(&ctl) == -EIO);
    assert(update_calls == 2);
    assert(write_count == 1);

    /* 5. happy path assert + deassert preserves W1C APPLE_PMGR_FLAGS */
    reset_mocks();
    hw_reg = APPLE_PMGR_FLAGS | APPLE_PMGR_PS_ACTIVE | (APPLE_PMGR_PS_ACTIVE << 4);
    assert(apple_reset_assert(&ctl) == 0);
    assert(write_count == 2);
    assert((write_log[0] & APPLE_PMGR_FLAGS) == 0);
    assert((write_log[1] & APPLE_PMGR_FLAGS) == 0);
    assert((hw_reg & APPLE_PMGR_FLAGS) == APPLE_PMGR_FLAGS);
    assert((hw_reg & (APPLE_PMGR_DEV_DISABLE | APPLE_PMGR_RESET)) ==
           (APPLE_PMGR_DEV_DISABLE | APPLE_PMGR_RESET));

    assert(apple_reset_deassert(&ctl) == 0);
    assert(write_count == 4);
    assert((write_log[2] & APPLE_PMGR_FLAGS) == 0);
    assert((write_log[3] & APPLE_PMGR_FLAGS) == 0);
    assert((hw_reg & APPLE_PMGR_FLAGS) == APPLE_PMGR_FLAGS);
    assert((hw_reg & (APPLE_PMGR_DEV_DISABLE | APPLE_PMGR_RESET)) == 0);
    return 0;
}
''')


def test_ps_set_preserves_w1c_flags_and_handles_poll_errors(tmp_path):
    _compile_and_run(tmp_path, r'''
int main(void)
{
    struct regmap map = { .id = 1 };
    struct apple_pmgr_priv priv = { .regmap = &map, .offset = 0x100 };
    struct udevice pmgr_dev = { .priv = &priv };
    struct power_domain pd = { .dev = &pmgr_dev };

    /* 1. ps_set must write 0 to W1C APPLE_PMGR_FLAGS so hardware status bits are preserved */
    reset_mocks();
    hw_reg = APPLE_PMGR_FLAGS; /* WAS_CLKGATED | WAS_PWRGATED set, PS_TARGET=0, PS_ACTUAL=0 */
    auto_complete_ps = true;
    assert(apple_pmgr_on(&pd) == 0);
    assert(write_count == 1);
    assert((write_log[0] & APPLE_PMGR_FLAGS) == 0);
    assert((hw_reg & APPLE_PMGR_FLAGS) == APPLE_PMGR_FLAGS);
    assert(FIELD_GET(APPLE_PMGR_PS_ACTUAL, hw_reg) == APPLE_PMGR_PS_ACTIVE);

    /* 2. Inherited active domain with AUTO_ENABLE returns early without writing */
    reset_mocks();
    hw_reg = APPLE_PMGR_AUTO_ENABLE | APPLE_PMGR_FLAGS |
             FIELD_PREP(APPLE_PMGR_PS_TARGET, APPLE_PMGR_PS_ACTIVE);
    assert(apple_pmgr_on(&pd) == 0);
    assert(write_count == 0);

    /* 3. Timeout logs timed out and returns -ETIMEDOUT */
    reset_mocks();
    hw_reg = 0;
    assert(apple_pmgr_on(&pd) == -ETIMEDOUT);
    assert(err_log_count == 1);
    assert(strstr(last_err_msg, "timed out") != NULL);

    /* 4. Regmap read failure during poll returns error and does not misreport timeout */
    reset_mocks();
    hw_reg = 0;
    fail_read_at = 2; /* first read succeeds in ps_set, second fails inside poll */
    fail_read_err = -ERANGE;
    assert(apple_pmgr_on(&pd) == -ERANGE);
    assert(err_log_count == 1);
    assert(strstr(last_err_msg, "timed out") == NULL);
    return 0;
}
''')


def test_probe_validates_regmap_offset_and_bind(tmp_path):
    _compile_and_run(tmp_path, r'''
int main(void)
{
    struct regmap map = { .id = 1 };
    struct apple_pmgr_priv priv = { 0 };
    struct udevice parent = { 0 };
    struct udevice dev = { .parent = &parent, .priv = &priv };

    /* 1. NULL regmap from syscon_get_regmap() must fail with -ENODEV */
    reset_mocks();
    mock_syscon_regmap = NULL;
    assert(apple_pmgr_probe(&dev) == -ENODEV);
    assert(bind_calls == 0);

    /* 2. ERR_PTR regmap propagates exact error */
    reset_mocks();
    mock_syscon_regmap = ERR_PTR(-ENOEXEC);
    assert(apple_pmgr_probe(&dev) == -ENOEXEC);
    assert(bind_calls == 0);

    /* 3. Unaligned DT reg offset must be rejected with -EINVAL */
    reset_mocks();
    mock_syscon_regmap = &map;
    mock_read_u32_val = 0x102;
    assert(apple_pmgr_probe(&dev) == -EINVAL);
    assert(bind_calls == 0);

    /* 4. device_bind() failure must propagate instead of returning 0 */
    reset_mocks();
    mock_syscon_regmap = &map;
    mock_read_u32_val = 0x100;
    mock_bind_ret = -ENOMEM;
    assert(apple_pmgr_probe(&dev) == -ENOMEM);
    assert(bind_calls == 1);

    /* 5. Happy path */
    reset_mocks();
    mock_syscon_regmap = &map;
    mock_read_u32_val = 0x108;
    mock_bind_ret = 0;
    assert(apple_pmgr_probe(&dev) == 0);
    assert(priv.regmap == &map);
    assert(priv.offset == 0x108);
    assert(bind_calls == 1);

    /* Removal frees the parent's private data but keeps its child bound. */
    memset(&priv, 0, sizeof(priv));
    assert(apple_pmgr_probe(&dev) == 0);
    assert(priv.regmap == &map);
    assert(priv.offset == 0x108);
    assert(bind_calls == 1);
    return 0;
}
''')
