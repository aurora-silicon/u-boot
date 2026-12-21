# SPDX-License-Identifier: GPL-2.0+
"""Host-check the EFI variable file backend and its handoff to the built-in seed."""
from pathlib import Path
import subprocess

import pytest


HARNESS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define __maybe_unused __attribute__((unused))
#define loff_t int64_t
#define log_debug(...) ((void)0)
#define log_warning(...) ((void)0)
#define log_info(...) ((void)0)
#define log_err(...) ((void)0)
#define map_to_sysmem(ptr) ((uintptr_t)(ptr))
#define IS_ENABLED(option) (option)
#define CONFIG_EFI_VARIABLE_NO_STORE 0
#define CONFIG_EFI_VARIABLES_PRESEED 1
#define EFI_VARIABLE_NON_VOLATILE 1
#define EFI_VAR_BUF_SIZE 4096
#define EFI_VAR_FILE_NAME "ubootefi.var"

typedef uintptr_t efi_status_t;
enum { EFI_SUCCESS, EFI_DEVICE_ERROR, EFI_WRITE_PROTECTED, EFI_OUT_OF_RESOURCES };
enum { UCLASS_INVALID, UCLASS_NVME, FS_TYPE_ANY };
static struct { int uclass_id, devnum, part; } efi_system_partition = {
	UCLASS_NVME, 0, 2
};
struct efi_var_file {
	uint64_t reserved, magic;
	uint32_t length, crc32;
};

static struct efi_var_file seed;
#define __efi_var_file_begin (&seed)
static bool enforced, missing, short_write;
static unsigned int selects, reads, imports, seeds, collections, writes;

static bool efi_aurora_enforce_policy(void)
{
	return enforced;
}

static const char *blk_get_uclass_name(int id)
{
	assert(id == UCLASS_NVME);
	return "nvme";
}

static int fs_set_blk_dev(const char *dev, const char *part, int type)
{
	assert(!enforced);
	assert(!strcmp(dev, "nvme") && !strcmp(part, "0:2"));
	assert(type == FS_TYPE_ANY);
	selects++;
	return 0;
}

static int fs_read(const char *path, uintptr_t addr, loff_t offset,
		   loff_t size, loff_t *actual)
{
	struct efi_var_file *file = (void *)addr;

	assert(!enforced && !strcmp(path, EFI_VAR_FILE_NAME));
	assert(offset == 0 && size == EFI_VAR_BUF_SIZE);
	reads++;
	if (missing)
		return -1;
	file->length = sizeof(*file);
	*actual = file->length;
	return 0;
}

static efi_status_t efi_var_restore(struct efi_var_file *file, bool safe)
{
	if (safe) {
		assert(file == &seed);
		seeds++;
	} else {
		assert(!enforced && !seeds);
		assert(file != &seed && file->length == sizeof(*file));
		imports++;
	}
	return EFI_SUCCESS;
}

static efi_status_t efi_var_collect(struct efi_var_file **buf, loff_t *len,
				    uint32_t mask)
{
	assert(!enforced && mask == EFI_VARIABLE_NON_VOLATILE);
	collections++;
	*buf = calloc(1, sizeof(**buf));
	assert(*buf);
	(*buf)->length = sizeof(**buf);
	*len = (*buf)->length;
	return EFI_SUCCESS;
}

static int fs_write(const char *path, uintptr_t addr, loff_t offset,
		    loff_t size, loff_t *actual)
{
	struct efi_var_file *file = (void *)addr;

	assert(!enforced && !strcmp(path, EFI_VAR_FILE_NAME));
	assert(offset == 0 && size == file->length && collections == 1);
	writes++;
	*actual = short_write ? size - 1 : size;
	return 0;
}

static void *file_alloc(size_t count, size_t size)
{
	assert(!enforced);
	return calloc(count, size);
}

#define calloc file_alloc
#include "lib/efi_loader/efi_var_file.c"
#undef calloc

static efi_status_t efi_var_mem_init(void)
{
	return EFI_SUCCESS;
}

static efi_status_t efi_init_secure_state(void)
{
	assert(seeds == 1);
	return EFI_SUCCESS;
}

@INIT_VARIABLES@

int main(int argc, char **argv)
{
	assert(argc == 2);
	enforced = !strcmp(argv[1], "enforced");
	missing = !strcmp(argv[1], "missing");
	short_write = !strcmp(argv[1], "short-write");
	assert(enforced || missing || short_write || !strcmp(argv[1], "legacy"));

	/* The file is untrusted. Only the built-in seed is restored as safe. */
	assert(efi_init_variables() == EFI_SUCCESS);
	assert(seeds == 1 && reads == !enforced);
	assert(imports == (!enforced && !missing));
	if (enforced) {
		assert(efi_var_from_storage() == EFI_SUCCESS);
		assert(efi_var_to_storage() == EFI_WRITE_PROTECTED);
		assert(!selects && !collections && !writes);
	} else {
		efi_status_t expected = short_write ? EFI_DEVICE_ERROR : EFI_SUCCESS;

		assert(efi_var_to_storage() == expected);
		assert(selects == 2 && collections == 1 && writes == 1);
	}
	return 0;
}
'''


@pytest.fixture(scope='module')
def var_file_binary(tmp_path_factory):
    repo = Path(__file__).resolve().parents[3]
    tmp = tmp_path_factory.mktemp('apple-efi-var-file')
    # Supply host stubs without adding U-Boot's include/ ahead of libc.
    for header in ('charset', 'fs', 'log', 'malloc', 'mapmem', 'efi_loader',
                   'efi_variable'):
        (tmp / f'{header}.h').touch()
    # Compile the real caller too, so an error return that skips preseed fails.
    source = (repo / 'lib/efi_loader/efi_variable.c').read_text()
    start = source.index('efi_status_t efi_init_variables(void)')
    init = source[start:source.index('\n}', start) + 2]
    harness = tmp / 'var_file.c'
    harness.write_text(HARNESS.replace('@INIT_VARIABLES@', init))
    binary = tmp / 'var_file'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-Wno-sign-compare', '-I', str(tmp), '-I', str(repo),
                    str(harness), '-o', str(binary)], check=True)
    return binary


@pytest.mark.parametrize('mode', ['enforced', 'legacy', 'missing', 'short-write'])
def test_apple_efi_var_file(var_file_binary, mode):
    subprocess.run([str(var_file_binary), mode], check=True)
