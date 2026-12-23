# SPDX-License-Identifier: GPL-2.0+
"""Host ASan/UBSan tests for board_late_init() in arch/arm/mach-apple/board.c."""

from pathlib import Path
import subprocess
import pytest


def extract_board_late_init(source):
    comp_def = source.index('#define KERNEL_COMP_SIZE')
    lmb_def_end = source.index('\n', source.index('#define lmb_alloc(')) + 1
    defs = source[comp_def:lmb_def_end]
    start = source.index('int board_late_init(void)')
    end = source.index('\n}\n', start) + 3
    return defs + '\n' + source[start:end]


HARNESS_HEAD = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint32_t u32;
typedef uint64_t u64;
typedef uint64_t phys_addr_t;
typedef uint64_t phys_size_t;
typedef struct { int valid; } ofnode;

#define SZ_2M	(2UL * 1024 * 1024)
#define SZ_4M	(4UL * 1024 * 1024)
#define SZ_128M	(128UL * 1024 * 1024)
#define SZ_1G	(1024UL * 1024 * 1024)

#define UCLASS_NVME 1
#define LMB_MEM_ALLOC_ANY 0
#define LMB_NONE 0
#define IS_ENABLED(cfg) 0

static inline ofnode ofnode_null(void)
{
	ofnode n = { 0 };

	return n;
}

static inline bool ofnode_valid(ofnode n)
{
	return n.valid != 0;
}

struct env_entry {
	char name[64];
	char str_val[64];
	u64 hex_val;
	bool is_hex;
};

static struct env_entry env_entries[32];
static size_t env_count;

struct lmb_call {
	phys_size_t size;
	phys_addr_t addr;
};

static struct lmb_call lmb_calls[16];
static size_t lmb_call_count;
static phys_addr_t next_lmb_addr = 0x10080000000ULL;
static int fail_lmb_call = -1;
static int warning_count;

static void reset_env(void)
{
	memset(env_entries, 0, sizeof(env_entries));
	env_count = 0;
	memset(lmb_calls, 0, sizeof(lmb_calls));
	lmb_call_count = 0;
	next_lmb_addr = 0x10080000000ULL;
	fail_lmb_call = -1;
	warning_count = 0;
}

static int env_set(const char *name, const char *val)
{
	assert(env_count < 32);
	snprintf(env_entries[env_count].name, sizeof(env_entries[0].name), "%s", name);
	snprintf(env_entries[env_count].str_val, sizeof(env_entries[0].str_val), "%s",
		 val ? val : "");
	env_entries[env_count].is_hex = false;
	env_count++;
	return 0;
}

static int env_set_hex(const char *name, u64 val)
{
	assert(env_count < 32);
	snprintf(env_entries[env_count].name, sizeof(env_entries[0].name), "%s", name);
	env_entries[env_count].hex_val = val;
	env_entries[env_count].is_hex = true;
	env_count++;
	return 0;
}

static const struct env_entry *find_env(const char *name)
{
	for (size_t i = 0; i < env_count; i++) {
		if (!strcmp(env_entries[i].name, name))
			return &env_entries[i];
	}
	return NULL;
}

static int lmb_alloc_mem(int type, phys_size_t align, phys_addr_t *addr,
			 phys_size_t size, int flags)
{
	(void)type;
	(void)flags;
	assert(align == SZ_2M);
	if (fail_lmb_call >= 0 && (int)lmb_call_count == fail_lmb_call) {
		lmb_call_count++;
		return -1;
	}
	assert(lmb_call_count < 16);
	*addr = next_lmb_addr;
	lmb_calls[lmb_call_count].size = size;
	lmb_calls[lmb_call_count].addr = *addr;
	lmb_call_count++;
	next_lmb_addr += size;
	return 0;
}

static const char *blk_get_uclass_name(int id)
{
	(void)id;
	return "nvme";
}

static char *asahi_esp_devpart(void) { return "0:1"; }
static ofnode apple_retained_mtp(void) { return ofnode_null(); }
static int j713_prepare_input(ofnode n) { (void)n; return 0; }
static bool apple_mtp_keyboard_enabled(void) { return false; }
static void apple_efi_late_init(void) {}
static void apple_typec_late_init(bool start_keyboard) { (void)start_keyboard; }
static bool apple_boot_enforced(void) { return false; }
static void apple_enforced_late_init(void) {}
#define log_warning(...) do { warning_count++; } while (0)
"""

HARNESS_TAIL = r"""
static int test_kernel_comp_size_and_lmb_budget(void)
{
	const struct env_entry *comp_addr, *comp_size;
	u64 total_lmb = 0;

	reset_env();
	if (board_late_init() != 0) {
		fprintf(stderr, "board_late_init returned non-zero\n");
		return 1;
	}
	if (warning_count != 0) {
		fprintf(stderr, "unexpected warnings: %d\n", warning_count);
		return 1;
	}

	comp_addr = find_env("kernel_comp_addr_r");
	comp_size = find_env("kernel_comp_size");
	if (!comp_addr || !comp_addr->is_hex || !comp_size || !comp_size->is_hex) {
		fprintf(stderr, "missing kernel_comp_addr_r or kernel_comp_size\n");
		return 1;
	}
	if (comp_size->hex_val != KERNEL_COMP_SIZE) {
		fprintf(stderr,
			"kernel_comp_size mismatch: got %#llx, expected %#lx (KERNEL_COMP_SIZE)\n",
			(unsigned long long)comp_size->hex_val,
			(unsigned long)KERNEL_COMP_SIZE);
		return 1;
	}
	if (comp_addr->hex_val < 0x10080000000ULL) {
		fprintf(stderr, "kernel_comp_addr_r invalid: %#llx\n",
			(unsigned long long)comp_addr->hex_val);
		return 1;
	}

	/*
	 * Seven LMB allocations: loadaddr (1G), fdt_addr_r (2M),
	 * kernel_addr_r (128M), ramdisk_addr_r (1G), kernel_comp_addr_r (128M),
	 * scriptaddr (4M), pxefile_addr_r (4M). kernel_comp_size must NOT
	 * allocate an extra 128M LMB region.
	 */
	if (lmb_call_count != 7) {
		fprintf(stderr, "unexpected LMB allocation count: got %zu, expected 7\n",
			lmb_call_count);
		return 1;
	}
	for (size_t i = 0; i < lmb_call_count; i++)
		total_lmb += lmb_calls[i].size;
	if (total_lmb != (SZ_1G + SZ_2M + SZ_128M + SZ_1G + KERNEL_COMP_SIZE + SZ_4M + SZ_4M)) {
		fprintf(stderr, "unexpected total LMB bytes: %#llx\n",
			(unsigned long long)total_lmb);
		return 1;
	}

	return 0;
}

static int test_lmb_alloc_failure_warns(void)
{
	reset_env();
	fail_lmb_call = 4; /* kernel_comp_addr_r allocation */
	if (board_late_init() != 0) {
		fprintf(stderr, "board_late_init returned non-zero on lmb failure\n");
		return 1;
	}
	if (warning_count != 1) {
		fprintf(stderr, "expected 1 warning on lmb failure, got %d\n", warning_count);
		return 1;
	}
	return 0;
}

int main(int argc, char **argv)
{
	if (argc != 2)
		return 2;
	if (!strcmp(argv[1], "kernel_comp_size_and_lmb_budget"))
		return test_kernel_comp_size_and_lmb_budget();
	if (!strcmp(argv[1], "lmb_alloc_failure_warns"))
		return test_lmb_alloc_failure_warns();
	return 2;
}
"""


@pytest.fixture(scope="module")
def apple_board_late_init_bin(tmp_path_factory):
    repo_root = Path(__file__).resolve().parents[3]
    board_src = (repo_root / "arch" / "arm" / "mach-apple" / "board.c").read_text()
    extracted = extract_board_late_init(board_src)
    build_dir = tmp_path_factory.mktemp("apple_board_late_init")
    harness = build_dir / "harness.c"
    harness.write_text(HARNESS_HEAD + extracted + HARNESS_TAIL)
    exe = build_dir / "apple_board_late_init_test"
    cmd = [
        "gcc",
        "-std=gnu11",
        "-O1",
        "-g",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fsanitize=address,undefined",
        "-fno-sanitize-recover=all",
        str(harness),
        "-o",
        str(exe),
    ]
    subprocess.run(cmd, check=True)
    return exe


@pytest.mark.parametrize(
    "case",
    [
        "kernel_comp_size_and_lmb_budget",
        "lmb_alloc_failure_warns",
    ],
)
def test_apple_board_late_init(apple_board_late_init_bin, case):
    res = subprocess.run(
        [str(apple_board_late_init_bin), case],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"{case} failed ({res.returncode}):\n{res.stderr}"
