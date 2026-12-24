// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * Test restoring UEFI variables from the variable file format
 */

#include <charset.h>
#include <efi_loader.h>
#include <efi_variable.h>
#include <malloc.h>
#include <test/lib.h>
#include <test/test.h>
#include <test/ut.h>
#include <u-boot/crc.h>

#define TEST_ATTR	(EFI_VARIABLE_NON_VOLATILE | \
			 EFI_VARIABLE_BOOTSERVICE_ACCESS)
#define FILE_HDR	sizeof(struct efi_var_file)
#define ENTRY_HDR	sizeof(struct efi_var_entry)

static const efi_guid_t test_guid =
	EFI_GUID(0x3a1c7f52, 0x0d64, 0x4b1e,
		 0x9c, 0x35, 0x51, 0x7e, 0x20, 0x8b, 0xd4, 0x6f);

/* Static, so that AddressSanitizer guards the end of the buffer */
static u8 file_buf[256] __aligned(8);

/* Append a padded entry at offset @pos, return the offset of the next one */
static u32 add_entry(u32 pos, const u16 *name, const void *data, u32 len)
{
	struct efi_var_entry *var = (void *)(file_buf + pos);
	u32 name_size = u16_strsize(name);

	var->length = len;
	var->attr = TEST_ATTR;
	var->time = 0;
	guidcpy(&var->guid, &test_guid);
	memcpy(var->name, name, name_size);
	memcpy((u8 *)var->name + name_size, data, len);

	return ALIGN(pos + ENTRY_HDR + name_size + len, 8);
}

/* Restore a file of @len bytes after giving it a valid header */
static efi_status_t restore(struct efi_var_file *buf, u32 len)
{
	buf->reserved = 0;
	buf->magic = EFI_VAR_FILE_MAGIC;
	buf->length = len;
	buf->crc32 = crc32(0, (u8 *)buf->var, len - FILE_HDR);

	return efi_var_restore(buf, false);
}

static bool var_is(const u16 *name, const void *data, u32 len)
{
	struct efi_var_entry *var = efi_var_mem_find(&test_guid, name, NULL);

	return var && var->attr == TEST_ATTR && var->length == len &&
	       !memcmp(var->name + u16_strlen(name) + 1, data, len);
}

static bool var_exists(const u16 *name)
{
	return efi_var_mem_find(&test_guid, name, NULL);
}

static void forget(const u16 *name)
{
	efi_var_mem_del(efi_var_mem_find(&test_guid, name, NULL));
}

/* All paddings between entries, and data ending right at the end of the file */
static int lib_test_efi_var_restore_valid(struct unit_test_state *uts)
{
	static const u16 * const names[] = { u"A", u"Bc", u"Def", u"Ghij" };
	u32 pos, len, i;

	ut_asserteq_64(EFI_SUCCESS, efi_init_obj_list());

	/* no variables at all */
	memset(file_buf, 0, sizeof(file_buf));
	ut_asserteq_64(EFI_SUCCESS, restore((void *)file_buf, FILE_HDR));

	for (len = 1; len <= 9; len++) {
		memset(file_buf, 0, sizeof(file_buf));
		pos = FILE_HDR;
		for (i = 0; i < ARRAY_SIZE(names); i++)
			pos = add_entry(pos, names[i], "123456789", len);
		ut_assert(pos <= sizeof(file_buf));
		ut_asserteq_64(EFI_SUCCESS, restore((void *)file_buf, pos));
		for (i = 0; i < ARRAY_SIZE(names); i++) {
			ut_assert(var_is(names[i], "123456789", len));
			forget(names[i]);
		}
	}

	/* an entry without data is skipped, the one after it is not */
	memset(file_buf, 0, sizeof(file_buf));
	pos = add_entry(FILE_HDR, u"Empty", "", 0);
	pos = add_entry(pos, u"Next", "xyz", 3);
	ut_asserteq_64(EFI_SUCCESS, restore((void *)file_buf, pos));
	ut_assert(!var_exists(u"Empty"));
	ut_assert(var_is(u"Next", "xyz", 3));
	forget(u"Next");

	/* the last entry does not need padding */
	memset(file_buf, 0, sizeof(file_buf));
	add_entry(FILE_HDR, u"Bc", "xyz", 3);
	ut_asserteq_64(EFI_SUCCESS,
		       restore((void *)file_buf, FILE_HDR + ENTRY_HDR + 6 + 3));
	ut_assert(var_is(u"Bc", "xyz", 3));
	forget(u"Bc");

	return 0;
}
LIB_TEST(lib_test_efi_var_restore_valid, 0);

/* What efi_var_collect() writes is restored unchanged */
static int lib_test_efi_var_restore_collected(struct unit_test_state *uts)
{
	static const u16 * const names[] = { u"OddName", u"EvenName", u"X" };
	static const u32 lens[] = { 5, 7, 1 };
	struct efi_var_file *buf;
	efi_status_t ret;
	loff_t len;
	int i;

	ut_asserteq_64(EFI_SUCCESS, efi_init_obj_list());
	for (i = 0; i < ARRAY_SIZE(names); i++)
		ut_asserteq_64(EFI_SUCCESS,
			       efi_var_mem_ins(names[i], &test_guid, TEST_ATTR,
					       lens[i], "abcdefg", 0, NULL, 0,
					       NULL));
	ut_asserteq_64(EFI_SUCCESS,
		       efi_var_collect(&buf, &len, EFI_VARIABLE_NON_VOLATILE));
	for (i = 0; i < ARRAY_SIZE(names); i++)
		forget(names[i]);

	ret = efi_var_restore(buf, false);
	free(buf);
	ut_asserteq_64(EFI_SUCCESS, ret);
	for (i = 0; i < ARRAY_SIZE(names); i++) {
		ut_assert(var_is(names[i], "abcdefg", lens[i]));
		forget(names[i]);
	}

	return 0;
}
LIB_TEST(lib_test_efi_var_restore_collected, 0);

/*
 * Fill the end of file_buf with a file of @size bytes: "Good", which takes 48
 * bytes, and what the caller puts behind it
 */
#define BAD_POS		(FILE_HDR + 48)

static struct efi_var_file *good_file(u32 size)
{
	u32 base = sizeof(file_buf) - size;

	memset(file_buf, 0, sizeof(file_buf));
	add_entry(base + FILE_HDR, u"Good", "abc", 3);

	return (void *)(file_buf + base);
}

/* A file with data reaching past its end is refused as a whole */
static int lib_test_efi_var_restore_data_bounds(struct unit_test_state *uts)
{
	static const u32 lens[] = { 9, 16, 0x7fffffff, 0xfffffff8, 0xffffffff };
	u32 size = BAD_POS + ENTRY_HDR + 8 + 8;
	struct efi_var_entry *var;
	struct efi_var_file *buf;
	int i;

	ut_asserteq_64(EFI_SUCCESS, efi_init_obj_list());

	for (i = 0; i < ARRAY_SIZE(lens); i++) {
		buf = good_file(size);
		add_entry(sizeof(file_buf) - size + BAD_POS, u"Bad", "12345678",
			  8);
		var = (void *)((u8 *)buf + BAD_POS);
		var->length = lens[i];
		ut_asserteq_64(EFI_INVALID_PARAMETER, restore(buf, size));
		ut_assert(!var_exists(u"Good"));
		ut_assert(!var_exists(u"Bad"));
	}

	return 0;
}
LIB_TEST(lib_test_efi_var_restore_data_bounds, 0);

/* The same for a name that is not terminated within the file */
static int lib_test_efi_var_restore_name_bounds(struct unit_test_state *uts)
{
	u32 size = BAD_POS + ENTRY_HDR + 8;
	struct efi_var_entry *var;
	struct efi_var_file *buf;

	ut_asserteq_64(EFI_SUCCESS, efi_init_obj_list());

	buf = good_file(size);
	var = (void *)((u8 *)buf + BAD_POS);
	var->length = 1;
	var->attr = TEST_ATTR;
	guidcpy(&var->guid, &test_guid);
	memcpy(var->name, u"Long", 8);
	ut_asserteq_64(EFI_INVALID_PARAMETER, restore(buf, size));
	ut_assert(!var_exists(u"Good"));

	return 0;
}
LIB_TEST(lib_test_efi_var_restore_name_bounds, 0);

/* And for a last entry cut off in its header or right behind it */
static int lib_test_efi_var_restore_short_entry(struct unit_test_state *uts)
{
	struct efi_var_file *buf;
	u32 size, i;

	ut_asserteq_64(EFI_SUCCESS, efi_init_obj_list());

	for (i = 8; i <= ENTRY_HDR; i += 8) {
		size = BAD_POS + i;
		buf = good_file(size);
		ut_asserteq_64(EFI_INVALID_PARAMETER, restore(buf, size));
		ut_assert(!var_exists(u"Good"));
	}

	return 0;
}
LIB_TEST(lib_test_efi_var_restore_short_entry, 0);
