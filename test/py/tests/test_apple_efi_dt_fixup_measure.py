# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host-check EFI image record preservation across EFI_DT_FIXUP_PROTOCOL.

Compiles the production lib/efi_loader/efi_aurora_measure.c and
lib/efi_loader/efi_dt_fixup.c directly against real libfdt and exercises:
  1. Unchanged-tree control path (normal efi_install_fdt + repeated fixup/copy).
  2. Replacement OS device tree via EFI_DT_FIXUP_PROTOCOL (both new buffer and
     in-place buffer reuse at the same address).
  3. Two-step fixup (EFI_DT_APPLY_FIXUPS followed by EFI_DT_INSTALL_TABLE),
     with and without another EFI image loaded in between.
  4. Identical EFI image measured twice (no drop, no duplicate).
  5. Subsequent EFI image measured after replacement tree installation (proving
     EFI_AURORA_FDT_ROOM is restored after image_setup_libfdt shrinks to 0).
  6. Unaligned replacement DTB pointer and tight buffer rollback safety.
  7. Audit/off/bad-signature chain state parity and absent-aura fallback.
  8. Summary properties that are not NUL-terminated strings.
"""
from pathlib import Path
import subprocess

import pytest


STUB_HEADERS = {
    'asm/global_data.h': '''
#ifndef _STUB_GLOBAL_DATA_H
#define _STUB_GLOBAL_DATA_H
struct global_data {
\tconst void *fdt_blob;
};
extern struct global_data *gd;
#define DECLARE_GLOBAL_DATA_PTR extern struct global_data *gd
#endif
''',
    'log.h': '''
#ifndef _STUB_LOG_H
#define _STUB_LOG_H
#include <stdio.h>
#define LOGC_EFI 0
#define log_debug(fmt, ...) do { (void)(fmt); } while (0)
#define log_info(fmt, ...) do { (void)(fmt); } while (0)
#define log_warning(fmt, ...) do { (void)(fmt); } while (0)
#define log_err(fmt, ...) do { (void)(fmt); } while (0)
#endif
''',
    'linux/libfdt.h': '''
#ifndef _STUB_LINUX_LIBFDT_H
#define _STUB_LINUX_LIBFDT_H
#include <libfdt.h>
#endif
''',
    'u-boot/sha256.h': '''
#ifndef _STUB_SHA256_H
#define _STUB_SHA256_H
#include <stddef.h>
#include <stdint.h>
#define SHA256_SUM_LEN 32
#define CHUNKSZ_SHA256 64
void sha256_csum_wd(const unsigned char *input, unsigned int ilen,
\t\t    unsigned char *output, unsigned int chunk_sz);
#endif
''',
    'fdt_support.h': '''
#ifndef _STUB_FDT_SUPPORT_H
#define _STUB_FDT_SUPPORT_H
int fdt_shrink_to_minimum(void *blob, unsigned int extrasize);
#endif
''',
    'efi_api.h': '''
#ifndef _STUB_EFI_API_H
#define _STUB_EFI_API_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int64_t s64;
typedef unsigned int uint;
typedef unsigned long ulong;
typedef uintptr_t efi_uintn_t;
typedef uintptr_t efi_status_t;
typedef struct { u8 b[16]; } efi_guid_t;
#define EFIAPI
#define EFI_SUCCESS 0UL
#define EFI_INVALID_PARAMETER 2UL
#define EFI_BUFFER_TOO_SMALL 5UL
#define EFI_OUT_OF_RESOURCES 9UL
#define EFI_PAGE_SIZE 4096UL
#define EFI_PAGE_SHIFT 12
#define EFI_ALLOCATE_ADDRESS 2
#define EFI_RESERVED_MEMORY_TYPE 0
#define EFI_BOOT_SERVICES_DATA 4
#define EFI_DT_FIXUP_PROTOCOL_GUID { { 0xe6, 0x17, 0xd6, 0x4c, 0xfe, 0x5c, 0xbb, 0x4c, 0x9b, 0x11, 0xd2, 0x20, 0x46, 0x36, 0xe1, 0x26 } }
#define EFI_FDT_GUID { { 0xb1, 0xb6, 0x21, 0xd5, 0xf1, 0x9c, 0x41, 0xa5, 0x83, 0x0b, 0xd9, 0x15, 0x2c, 0x69, 0xaa, 0xe0 } }
#define EFI_RNG_PROTOCOL_GUID { { 0xab, 0x7a, 0x52, 0x31, 0x6f, 0xcb, 0x33, 0x43, 0x83, 0x53, 0x38, 0x34, 0x3c, 0x21, 0x11, 0x01 } }
#define EFI_NOT_FOUND 14UL
struct efi_handler { int unused; };
typedef void *efi_handle_t;
#endif
''',
    'efi_loader.h': '''
#ifndef _STUB_EFI_LOADER_H
#define _STUB_EFI_LOADER_H
#include <efi_api.h>
#include <linux/libfdt.h>
#ifndef __maybe_unused
#define __maybe_unused __attribute__((unused))
#endif
#define ARRAY_SIZE(x) (sizeof(x) / sizeof((x)[0]))
#define ALIGN(x, a) (((x) + ((a) - 1)) & ~((a) - 1))
#define ALIGN_DOWN(x, a) ((x) & ~((a) - 1))
#define CONFIG_SYS_FDT_PAD 0x4000
#define CONFIG_EFI_AURORA_MEASURE 1
#define IS_ENABLED(option) (option)
#define EFI_ENTRY(fmt, ...) do { (void)(fmt); } while (0)
#define EFI_EXIT(ret) (ret)
#define EFI_AURORA_FDT_ROOM 0x1000
struct bootm_headers { int dummy; };
extern const efi_guid_t efi_guid_fdt;
extern efi_handle_t efi_root;
bool efi_secure_boot_enabled(void);
bool efi_secure_boot_audit(void);
void *efi_get_configuration_table(const efi_guid_t *guid);
efi_status_t efi_install_configuration_table(const efi_guid_t *guid, void *table);
efi_status_t efi_allocate_pages(int type, int memory_type, efi_uintn_t pages, u64 *memory);
efi_status_t efi_add_memory_map(u64 start, u64 size, int memory_type);
efi_status_t efi_search_protocol(const efi_handle_t handle, const efi_guid_t *protocol_guid,
\t\t\t\t struct efi_handler **handler);
int image_setup_libfdt(struct bootm_headers *images, void *blob, bool lmb);
void efi_aurora_measure(const void *efi, size_t efi_size, bool authenticated);
void efi_aurora_flush(void *fdt);
void efi_aurora_reserve_room(void *fdt, size_t alloc_size);
#endif
''',
    'lmb.h': '''
#ifndef _STUB_LMB_H
#define _STUB_LMB_H
#include <efi_api.h>
#define LMB_NOMAP 1
#define LMB_NOOVERWRITE 2
static inline void lmb_ctxr_window_claim(u64 addr, u64 size, u32 flags)
{ (void)addr; (void)size; (void)flags; }
#endif
''',
    'efi_rng.h': '''
#ifndef _STUB_EFI_RNG_H
#define _STUB_EFI_RNG_H
#endif
''',
    'fdtdec.h': '''
#ifndef _STUB_FDTDEC_H
#define _STUB_FDTDEC_H
#include <efi_api.h>
#include <linux/libfdt.h>
typedef u64 fdt_addr_t;
typedef u64 fdt_size_t;
#define FDT_ADDR_T_NONE ((fdt_addr_t)-1)
static inline fdt_addr_t fdtdec_get_addr_size_auto_parent(
\tconst void *blob, int parent, int node, const char *prop_name,
\tint index, fdt_size_t *sizep, bool translate)
{
\t(void)blob; (void)parent; (void)node; (void)prop_name;
\t(void)index; (void)sizep; (void)translate;
\treturn FDT_ADDR_T_NONE;
}
static inline bool fdtdec_get_is_enabled(const void *blob, int node)
{ (void)blob; (void)node; return false; }
static inline bool fdtdec_get_bool(const void *blob, int node, const char *prop)
{ (void)blob; (void)node; (void)prop; return false; }
#endif
''',
    'mapmem.h': '''
#ifndef _STUB_MAPMEM_H
#define _STUB_MAPMEM_H
#include <stdint.h>
static inline void *map_sysmem(uintptr_t paddr, unsigned long len)
{ (void)len; return (void *)paddr; }
static inline uintptr_t map_to_sysmem(const void *ptr)
{ return (uintptr_t)ptr; }
#endif
''',
}

HARNESS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <asm/global_data.h>
#include <efi_loader.h>
#include <fdt_support.h>
#include <mapmem.h>
#include <u-boot/sha256.h>

static struct global_data test_gd;
struct global_data *gd = &test_gd;
const efi_guid_t efi_guid_fdt = EFI_FDT_GUID;
efi_handle_t efi_root = NULL;

static bool test_enforcing = true;
static bool test_audit = false;
static void *installed_fdt = NULL;
static int image_setup_calls = 0;

bool efi_secure_boot_enabled(void) { return test_enforcing; }
bool efi_secure_boot_audit(void) { return test_audit; }

efi_status_t efi_add_memory_map(u64 start, u64 size, int memory_type)
{
	(void)start; (void)size; (void)memory_type;
	return EFI_SUCCESS;
}

efi_status_t efi_search_protocol(const efi_handle_t handle,
				 const efi_guid_t *protocol_guid,
				 struct efi_handler **handler)
{
	(void)handle; (void)protocol_guid; (void)handler;
	return EFI_NOT_FOUND;
}

void *efi_get_configuration_table(const efi_guid_t *guid)
{
	if (guid && !memcmp(guid, &efi_guid_fdt, sizeof(*guid)))
		return installed_fdt;
	return NULL;
}

efi_status_t efi_install_configuration_table(const efi_guid_t *guid, void *table)
{
	if (guid && !memcmp(guid, &efi_guid_fdt, sizeof(*guid)))
		installed_fdt = table;
	return EFI_SUCCESS;
}

efi_status_t efi_allocate_pages(int type, int memory_type, efi_uintn_t pages, u64 *memory)
{
	(void)type; (void)memory_type; (void)pages; (void)memory;
	return EFI_SUCCESS;
}

/* Deterministic 32-byte digest distinct per payload for host testing */
void sha256_csum_wd(const unsigned char *input, unsigned int ilen,
		    unsigned char *output, unsigned int chunk_sz)
{
	unsigned int i;
	uint64_t h1 = 0x123456789abcdef0ULL, h2 = 0xfedcba9876543210ULL;
	(void)chunk_sz;

	for (i = 0; i < ilen; i++) {
		h1 = (h1 * 1315423911ULL) ^ input[i];
		h2 = (h2 * 2654435761ULL) ^ ((uint64_t)input[i] << (i & 7));
	}
	for (i = 0; i < SHA256_SUM_LEN; i++) {
		h1 ^= h1 >> 12; h1 ^= h1 << 25; h1 ^= h1 >> 27;
		h2 ^= h2 << 13; h2 ^= h2 >> 7; h2 ^= h2 << 17;
		output[i] = (unsigned char)((h1 ^ h2) >> ((i & 7) * 8));
	}
}

/* Faithful copy of boot/fdt_support.c:fdt_shrink_to_minimum() */
int fdt_shrink_to_minimum(void *blob, unsigned int extrasize)
{
	int i, total, ret, fdt_memrsv = 0;
	uint64_t addr, size;
	unsigned int actualsize;

	if (!blob)
		return 0;
	total = fdt_num_mem_rsv(blob);
	for (i = 0; i < total; i++) {
		fdt_get_mem_rsv(blob, i, &addr, &size);
		if (addr == (uintptr_t)blob) {
			fdt_del_mem_rsv(blob, i);
			fdt_memrsv = 1;
			break;
		}
	}
	actualsize = fdt_off_dt_strings(blob) + fdt_size_dt_strings(blob) +
		     5 * sizeof(struct fdt_reserve_entry);
	actualsize += extrasize;
	actualsize = ALIGN(actualsize + ((uintptr_t)blob & 0xfff), 0x1000);
	actualsize = actualsize - ((uintptr_t)blob & 0xfff);
	fdt_set_totalsize(blob, actualsize);
	if (fdt_memrsv) {
		ret = fdt_add_mem_rsv(blob, map_to_sysmem(blob), actualsize);
		if (ret < 0)
			return ret;
	}
	return actualsize;
}

/* Faithful simulation of image_setup_libfdt(): creates /chosen if needed and
 * ends with fdt_shrink_to_minimum(blob, 0) just like boot/image-fdt.c:725.
 */
int image_setup_libfdt(struct bootm_headers *images, void *blob, bool lmb)
{
	int chosen;
	(void)images; (void)lmb;

	image_setup_calls++;
	chosen = fdt_path_offset(blob, "/chosen");
	if (chosen < 0) {
		chosen = fdt_add_subnode(blob, 0, "chosen");
		if (chosen < 0)
			return chosen;
	}
	return fdt_shrink_to_minimum(blob, 0) < 0 ? -1 : 0;
}

#include "MEASURE_PROD"
#include "FIXUP_PROD"

static void reset_measure_state(void)
{
	pending_cnt = 0;
	memset(pending, 0, sizeof(pending));
	installed_fdt = NULL;
	test_gd.fdt_blob = NULL;
	image_setup_calls = 0;
}

static void *make_base_dtb(size_t buf_size, bool with_chosen, bool with_aura)
{
	void *buf = aligned_alloc(EFI_PAGE_SIZE, ALIGN(buf_size, EFI_PAGE_SIZE));
	assert(buf != NULL);
	memset(buf, 0, ALIGN(buf_size, EFI_PAGE_SIZE));
	assert(fdt_create_empty_tree(buf, buf_size) == 0);
	if (with_chosen) {
		int chosen = fdt_add_subnode(buf, 0, "chosen");
		assert(chosen >= 0);
		if (with_aura) {
			static const u8 coih[4] = { 0xde, 0xad, 0xbe, 0xef };
			static const u8 h0[SHA256_SUM_LEN] = { 0x11 };
			static const u8 h1[SHA256_SUM_LEN] = { 0x22 };
			int bs = fdt_add_subnode(buf, chosen, "aurora,boot-security");
			int m1, m0;
			assert(bs >= 0);
			assert(fdt_setprop_string(buf, bs, "compatible", "aurora,boot-security-v1") == 0);
			assert(fdt_setprop_u32(buf, bs, "#address-cells", 1) == 0);
			assert(fdt_setprop_u32(buf, bs, "#size-cells", 0) == 0);
			assert(fdt_setprop_string(buf, bs, "state", "verified") == 0);
			assert(fdt_setprop_string(buf, bs, "stage1-flavour", "secure") == 0);
			assert(fdt_setprop(buf, bs, "apple,lp-coih", coih, sizeof(coih)) == 0);
			/* Add m1 then m0 so FDT order is measurement@0, measurement@1 */
			m1 = fdt_add_subnode(buf, bs, "measurement@1");
			assert(m1 >= 0);
			assert(fdt_setprop_u32(buf, m1, "reg", 1) == 0);
			assert(fdt_setprop_string(buf, m1, "stage", "stage2") == 0);
			assert(fdt_setprop_string(buf, m1, "policy", "enforce") == 0);
			assert(fdt_setprop_string(buf, m1, "component", "u-boot") == 0);
			assert(fdt_setprop_string(buf, m1, "verdict", "verified") == 0);
			assert(fdt_setprop(buf, m1, "sha256", h1, sizeof(h1)) == 0);
			bs = fdt_path_offset(buf, "/chosen/aurora,boot-security");
			m0 = fdt_add_subnode(buf, bs, "measurement@0");
			assert(m0 >= 0);
			assert(fdt_setprop_u32(buf, m0, "reg", 0) == 0);
			assert(fdt_setprop_string(buf, m0, "stage", "stage1") == 0);
			assert(fdt_setprop_string(buf, m0, "policy", "enforce") == 0);
			assert(fdt_setprop_string(buf, m0, "component", "stage2") == 0);
			assert(fdt_setprop_string(buf, m0, "verdict", "verified") == 0);
			assert(fdt_setprop(buf, m0, "sha256", h0, sizeof(h0)) == 0);
		}
	}
	return buf;
}

static int count_subnodes(const void *fdt, int node)
{
	int sub, n = 0;
	fdt_for_each_subnode(sub, fdt, node)
		n++;
	return n;
}

static void assert_str_prop(const void *fdt, int node, const char *prop, const char *want)
{
	int len = 0;
	const char *val = fdt_getprop(fdt, node, prop, &len);
	if (!val || len != (int)strlen(want) + 1 || strcmp(val, want)) {
		fprintf(stderr, "FAIL prop %s: got=%s want=%s\n",
			prop, val ? val : "<NULL>", want);
		exit(1);
	}
}

static void assert_uboot_entry(const void *fdt, int bs, int idx,
			       const void *payload, size_t payload_len,
			       const char *policy, const char *verdict)
{
	char name[32];
	u8 expected[SHA256_SUM_LEN];
	int sub, len = 0;
	const void *got;
	const fdt32_t *regp;

	snprintf(name, sizeof(name), "measurement@%d", idx);
	sub = fdt_subnode_offset(fdt, bs, name);
	if (sub < 0) {
		fprintf(stderr, "FAIL missing %s\n", name);
		exit(1);
	}
	regp = fdt_getprop(fdt, sub, "reg", &len);
	assert(regp && len == 4 && fdt32_to_cpu(*regp) == (u32)idx);
	assert_str_prop(fdt, sub, "stage", "u-boot");
	assert_str_prop(fdt, sub, "component", "efi-image");
	assert_str_prop(fdt, sub, "policy", policy);
	assert_str_prop(fdt, sub, "verdict", verdict);
	sha256_csum_wd(payload, payload_len, expected, CHUNKSZ_SHA256);
	got = fdt_getprop(fdt, sub, "sha256", &len);
	assert(got && len == SHA256_SUM_LEN && !memcmp(got, expected, SHA256_SUM_LEN));
}

static void assert_aura_prefix(const void *fdt, int bs)
{
	static const u8 coih[4] = { 0xde, 0xad, 0xbe, 0xef };
	int m0, m1, len = 0;
	const void *got;

	assert_str_prop(fdt, bs, "compatible", "aurora,boot-security-v1");
	assert_str_prop(fdt, bs, "stage1-flavour", "secure");
	got = fdt_getprop(fdt, bs, "apple,lp-coih", &len);
	assert(got && len == 4 && !memcmp(got, coih, 4));
	m0 = fdt_subnode_offset(fdt, bs, "measurement@0");
	m1 = fdt_subnode_offset(fdt, bs, "measurement@1");
	assert(m0 >= 0 && m1 >= 0);
	assert_str_prop(fdt, m0, "stage", "stage1");
	assert_str_prop(fdt, m1, "stage", "stage2");
	/* Ensure aura order preserved (measurement@0 before measurement@1) */
	assert(m0 < m1);
}

/* Case 1: replacement OS DTB via EFI_DT_FIXUP_PROTOCOL retains aura + earlier EFI images */
static void test_replacement_tree(void)
{
	const char img1[] = "shim-efi-binary";
	const char img2[] = "uki-efi-binary";
	const char img3[] = "post-replacement-efi";
	void *ctrl, *orig, *repl;
	efi_uintn_t bufsz = 0x8000;
	int bs;

	reset_measure_state();
	test_enforcing = true;
	test_audit = false;

	ctrl = make_base_dtb(0x4000, true, true);
	test_gd.fdt_blob = ctrl;

	/* Normal installation into orig */
	orig = make_base_dtb(0x8000, true, true);
	efi_install_configuration_table(&efi_guid_fdt, orig);
	efi_aurora_measure(img1, sizeof(img1), true);
	efi_aurora_measure(img2, sizeof(img2), true);

	/* Control check: orig has 2 aura + 2 u-boot measurements */
	bs = fdt_path_offset(orig, "/chosen/aurora,boot-security");
	assert(bs >= 0 && count_subnodes(orig, bs) == 4);
	assert_aura_prefix(orig, bs);
	assert_uboot_entry(orig, bs, 2, img1, sizeof(img1), "enforce", "verified");
	assert_uboot_entry(orig, bs, 3, img2, sizeof(img2), "enforce", "verified");
	assert_str_prop(orig, bs, "state", "verified");
	assert_str_prop(orig, bs, "uefi-secure-boot", "enforcing");

	/* UKI supplies a fresh replacement OS DTB (no aurora,boot-security) */
	repl = make_base_dtb(bufsz, true, false);
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, repl, &bufsz,
				       EFI_DT_APPLY_FIXUPS |
				       EFI_DT_RESERVE_MEMORY |
				       EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	assert(installed_fdt == repl);

	bs = fdt_path_offset(repl, "/chosen/aurora,boot-security");
	if (bs < 0) {
		fprintf(stderr, "FAIL test_replacement_tree: /chosen/aurora,boot-security missing\n");
		exit(1);
	}
	assert(count_subnodes(repl, bs) == 4);
	assert_aura_prefix(repl, bs);
	assert_uboot_entry(repl, bs, 2, img1, sizeof(img1), "enforce", "verified");
	assert_uboot_entry(repl, bs, 3, img2, sizeof(img2), "enforce", "verified");
	assert_str_prop(repl, bs, "state", "verified");
	assert_str_prop(repl, bs, "uefi-secure-boot", "enforcing");

	/* Subsequent EFI image after replacement must also fit (EFI_AURORA_FDT_ROOM) */
	efi_aurora_measure(img3, sizeof(img3), true);
	bs = fdt_path_offset(repl, "/chosen/aurora,boot-security");
	assert(count_subnodes(repl, bs) == 5);
	assert_uboot_entry(repl, bs, 4, img3, sizeof(img3), "enforce", "verified");

	free(ctrl);
	free(orig);
	free(repl);
}

/* Case 2: unchanged tree & copied unchanged tree do not duplicate entries */
static void test_unchanged_tree_no_duplicates(void)
{
	const char img1[] = "grub-efi";
	void *ctrl, *orig, *copy;
	efi_uintn_t bufsz = 0x8000;
	int bs;

	reset_measure_state();
	test_enforcing = true;
	test_audit = false;

	ctrl = make_base_dtb(0x4000, true, true);
	test_gd.fdt_blob = ctrl;

	orig = make_base_dtb(bufsz, true, true);
	efi_install_configuration_table(&efi_guid_fdt, orig);
	efi_aurora_measure(img1, sizeof(img1), true);

	/* Calling fixup on unchanged orig must not repeat records */
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, orig, &bufsz,
				       EFI_DT_APPLY_FIXUPS | EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	bs = fdt_path_offset(orig, "/chosen/aurora,boot-security");
	assert(bs >= 0 && count_subnodes(orig, bs) == 3);
	assert_uboot_entry(orig, bs, 2, img1, sizeof(img1), "enforce", "verified");

	/* Copying the already-flushed tree to a new buffer must also not duplicate */
	copy = aligned_alloc(EFI_PAGE_SIZE, bufsz);
	assert(copy != NULL);
	memcpy(copy, orig, fdt_totalsize(orig));
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, copy, &bufsz,
				       EFI_DT_APPLY_FIXUPS | EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	bs = fdt_path_offset(copy, "/chosen/aurora,boot-security");
	assert(bs >= 0 && count_subnodes(copy, bs) == 3);
	assert_uboot_entry(copy, bs, 2, img1, sizeof(img1), "enforce", "verified");

	free(ctrl);
	free(orig);
	free(copy);
}

/* Case 3: in-place buffer reuse (fresh replacement written to same address) */
static void test_inplace_buffer_reuse(void)
{
	const char img1[] = "uki-inplace";
	void *ctrl, *buf, *fresh;
	efi_uintn_t bufsz = 0x8000;
	int bs;

	reset_measure_state();
	test_enforcing = true;
	test_audit = false;

	ctrl = make_base_dtb(0x4000, true, true);
	test_gd.fdt_blob = ctrl;

	buf = make_base_dtb(bufsz, true, true);
	efi_install_configuration_table(&efi_guid_fdt, buf);
	efi_aurora_measure(img1, sizeof(img1), true);

	/* Overwrite the EXACT SAME buffer pointer with a fresh OS DTB */
	fresh = make_base_dtb(bufsz, true, false);
	memcpy(buf, fresh, bufsz);
	free(fresh);

	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, buf, &bufsz,
				       EFI_DT_APPLY_FIXUPS | EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	bs = fdt_path_offset(buf, "/chosen/aurora,boot-security");
	if (bs < 0 || count_subnodes(buf, bs) != 3) {
		fprintf(stderr, "FAIL test_inplace_buffer_reuse: bs=%d count=%d\n",
			bs, bs >= 0 ? count_subnodes(buf, bs) : -1);
		exit(1);
	}
	assert_aura_prefix(buf, bs);
	assert_uboot_entry(buf, bs, 2, img1, sizeof(img1), "enforce", "verified");

	free(ctrl);
	free(buf);
}

/* Case 4: two-step fixup (APPLY_FIXUPS then INSTALL_TABLE) + identical images */
static void test_two_step_and_identical_images(void)
{
	const char same_img[] = "repeated-payload";
	const char later_img[] = "loaded-between-steps";
	void *ctrl, *repl;
	efi_uintn_t bufsz = 0x8000;
	int bs;

	reset_measure_state();
	test_enforcing = true;
	test_audit = false;

	ctrl = make_base_dtb(0x4000, true, true);
	test_gd.fdt_blob = ctrl;

	/* Measure identical image twice before replacement */
	efi_aurora_measure(same_img, sizeof(same_img), true);
	efi_aurora_measure(same_img, sizeof(same_img), true);

	repl = make_base_dtb(bufsz, true, false);
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, repl, &bufsz,
				       EFI_DT_APPLY_FIXUPS) == EFI_SUCCESS);
	bs = fdt_path_offset(repl, "/chosen/aurora,boot-security");
	assert(bs >= 0 && count_subnodes(repl, bs) == 4);
	assert_uboot_entry(repl, bs, 2, same_img, sizeof(same_img), "enforce", "verified");
	assert_uboot_entry(repl, bs, 3, same_img, sizeof(same_img), "enforce", "verified");

	/* Step 2 with no new image: zero duplicates */
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, repl, &bufsz,
				       EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	bs = fdt_path_offset(repl, "/chosen/aurora,boot-security");
	assert(count_subnodes(repl, bs) == 4);

	/* Measure a new image, then call INSTALL_TABLE again: only new image added */
	efi_aurora_measure(later_img, sizeof(later_img), true);
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, repl, &bufsz,
				       EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	bs = fdt_path_offset(repl, "/chosen/aurora,boot-security");
	assert(count_subnodes(repl, bs) == 5);
	assert_uboot_entry(repl, bs, 4, later_img, sizeof(later_img), "enforce", "verified");

	free(ctrl);
	free(repl);
}

/* Case 5: unaligned replacement DTB + tight buffer rollback + no-aura control tree */
static void test_unaligned_and_audit_and_no_aura(void)
{
	const char img1[] = "audit-bad-sig";
	unsigned char *raw;
	void *unaligned;
	efi_uintn_t bufsz = 0x6000;
	int bs;

	/* 5a: unaligned DTB with audit mode + bad signature */
	reset_measure_state();
	test_enforcing = false;
	test_audit = true;

	void *ctrl = make_base_dtb(0x4000, true, true);
	test_gd.fdt_blob = ctrl;

	efi_aurora_measure(img1, sizeof(img1), false);

	raw = calloc(1, bufsz + 256);
	assert(raw != NULL);
	unaligned = raw + 128; /* non-page-aligned */
	assert(fdt_create_empty_tree(unaligned, bufsz) == 0);
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, unaligned, &bufsz,
				       EFI_DT_APPLY_FIXUPS | EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	assert(fdt_totalsize(unaligned) <= bufsz);
	bs = fdt_path_offset(unaligned, "/chosen/aurora,boot-security");
	assert(bs >= 0 && count_subnodes(unaligned, bs) == 3);
	assert_aura_prefix(unaligned, bs);
	assert_uboot_entry(unaligned, bs, 2, img1, sizeof(img1), "audit", "bad-signature");
	assert_str_prop(unaligned, bs, "state", "partial");
	assert_str_prop(unaligned, bs, "uefi-secure-boot", "audit");
	free(raw);
	free(ctrl);

	/* 5b: no aura node in control DTB -> still replays U-Boot records */
	reset_measure_state();
	test_enforcing = true;
	test_audit = false;
	ctrl = make_base_dtb(0x4000, true, false);
	test_gd.fdt_blob = ctrl;
	efi_aurora_measure(img1, sizeof(img1), true);

	void *repl = make_base_dtb(bufsz, true, false);
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, repl, &bufsz,
				       EFI_DT_APPLY_FIXUPS | EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	bs = fdt_path_offset(repl, "/chosen/aurora,boot-security");
	assert(bs >= 0 && count_subnodes(repl, bs) == 1);
	assert_uboot_entry(repl, bs, 0, img1, sizeof(img1), "enforce", "verified");
	assert_str_prop(repl, bs, "state", "partial");
	assert_str_prop(repl, bs, "uefi-secure-boot", "enforcing");
	free(repl);
	free(ctrl);

	/* 5c: tight buffer on INSTALL_TABLE-only (no space to copy aura node) rolls back cleanly */
	reset_measure_state();
	test_enforcing = true;
	test_audit = false;
	ctrl = make_base_dtb(0x4000, true, true);
	test_gd.fdt_blob = ctrl;
	efi_aurora_measure(img1, sizeof(img1), true);

	void *tight = make_base_dtb(0x1000, true, false);
	assert(fdt_pack(tight) == 0);
	/* Give just enough room for the parent node + 1 prop, not all subnodes */
	size_t packed = fdt_totalsize(tight);
	fdt_set_totalsize(tight, packed + 96);
	efi_uintn_t tight_sz = packed + 96;
	assert(efi_dt_fixup_prot.fixup(&efi_dt_fixup_prot, tight, &tight_sz,
				       EFI_DT_INSTALL_TABLE) == EFI_SUCCESS);
	/* Must have rolled back partial /chosen/aurora,boot-security cleanly */
	assert(fdt_path_offset(tight, "/chosen/aurora,boot-security") < 0);
	free(tight);
	free(ctrl);
}

/* Case 6: only a terminated string is kept and put back */
static void test_unterminated_summary(void)
{
	const char img1[] = "unterminated-summary";
	char full[64], max[64];
	struct saved_prop sp;
	void *fdt;
	int bs, len;

	reset_measure_state();
	test_enforcing = true;
	test_audit = false;
	memset(full, 'A', sizeof(full));
	memset(max, 'B', sizeof(max));
	max[sizeof(max) - 1] = 0;

	fdt = make_base_dtb(0x4000, true, true);
	bs = record_node(fdt);
	assert(bs >= 0);

	/* the longest string that fits is saved and restored unchanged */
	assert(fdt_setprop(fdt, bs, "state", max, sizeof(max)) == 0);
	memset(&sp, 0xff, sizeof(sp));
	sp.name = "state";
	save_prop(fdt, bs, &sp);
	assert(sp.present);
	assert(fdt_setprop_string(fdt, bs, "state", "partial") == 0);
	restore_prop(fdt, bs, &sp);
	assert_str_prop(fdt, bs, "state", max);

	/* the same length without a NUL is not a string */
	assert(fdt_setprop(fdt, bs, "state", full, sizeof(full)) == 0);
	memset(&sp, 0xff, sizeof(sp));
	sp.name = "state";
	save_prop(fdt, bs, &sp);
	if (sp.present) {
		fprintf(stderr, "FAIL unterminated property saved as a string\n");
		exit(1);
	}
	restore_prop(fdt, bs, &sp);
	assert(!fdt_getprop(fdt, bs, "state", &len));

	/* and an unterminated "verified" does not make the chain verified */
	assert(fdt_setprop(fdt, bs, "state", "verified", 8) == 0);
	efi_install_configuration_table(&efi_guid_fdt, fdt);
	efi_aurora_measure(img1, sizeof(img1), true);
	bs = record_node(fdt);
	assert_uboot_entry(fdt, bs, 2, img1, sizeof(img1), "enforce", "verified");
	assert_str_prop(fdt, bs, "state", "partial");

	free(fdt);
}

int main(int argc, char **argv)
{
	int which = argc > 1 ? atoi(argv[1]) : 0;

	if (which == 0 || which == 1) test_replacement_tree();
	if (which == 0 || which == 2) test_unchanged_tree_no_duplicates();
	if (which == 0 || which == 3) test_inplace_buffer_reuse();
	if (which == 0 || which == 4) test_two_step_and_identical_images();
	if (which == 0 || which == 5) test_unaligned_and_audit_and_no_aura();
	if (which == 0 || which == 6) test_unterminated_summary();
	return 0;
}
'''


def build_harness(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    stubs = tmp_path / 'stubs'
    for rel, content in STUB_HEADERS.items():
        path = stubs / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    # Symlink the real efi_dt_fixup.h without putting u-boot's include/ ahead of libc
    (stubs / 'efi_dt_fixup.h').symlink_to(repo / 'include/efi_dt_fixup.h')
    src = tmp_path / 'harness.c'
    src.write_text(
        HARNESS
        .replace('MEASURE_PROD', str(repo / 'lib/efi_loader/efi_aurora_measure.c'))
        .replace('FIXUP_PROD', str(repo / 'lib/efi_loader/efi_dt_fixup.c'))
    )
    libfdt = repo / 'scripts/dtc/libfdt'
    names = ['fdt', 'fdt_ro', 'fdt_rw', 'fdt_sw', 'fdt_wip', 'fdt_empty_tree',
             'fdt_strerror', 'fdt_addresses']
    binary = tmp_path / 'efi_dt_fixup_measure_test'
    subprocess.run(
        ['cc', '-D_GNU_SOURCE', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
         '-Wno-sign-compare', '-Wno-unused-function', '-Wno-unused-parameter',
         '-I', str(stubs), '-I', str(libfdt),
         str(src), *[str(libfdt / (n + '.c')) for n in names],
         '-o', str(binary)],
        check=True,
    )
    return binary


@pytest.mark.parametrize('case', [1, 2, 3, 4, 5, 6])
def test_efi_dt_fixup_aurora_measure(tmp_path, case):
    binary = build_harness(tmp_path)
    subprocess.run([str(binary), str(case)], check=True)
