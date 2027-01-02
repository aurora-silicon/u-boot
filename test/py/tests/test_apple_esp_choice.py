# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host-check which ESP the Apple boot flow picks, and when it tells the OS."""
from pathlib import Path
import subprocess

import pytest

HARNESS = r'''
#include <ctype.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#define UUID_STR_LEN 36
#define MAX_SEARCH_PARTITIONS 128
#define PART_EFI_SYSTEM_PARTITION (1 << 2)
#define UCLASS_NVME 1
#define UCLASS_INVALID -1
typedef int ofnode;
#define CONFIG_NVME_APPLE 1
#define IS_ENABLED(option) (option)
#define DM_DRIVER_GET(name) (&name)
struct driver { int unused; };
static const struct driver apple_nvme, other_nvme;
struct udevice { const struct driver *driver; };
struct blk_desc { struct udevice *bdev; };
struct disk_partition { char uuid[UUID_STR_LEN + 1]; int bootable; };
/* As the EFI disk probe leaves it: the first ESP it found. */
static struct { int uclass_id, devnum, part; } efi_system_partition = {
	UCLASS_NVME, 0, 1
};

/* Test disk: argv[2..] are "uuid:flags", E = ESP, R = readable,
 * L = EFI/BOOT/BOOTAA64.EFI, V = vendorfw/firmware.cpio,
 * I = aurora/install-ids. */
static int nparts;
static char *pid[16], *pflags[16];
static const char *named, *legacy;
static bool enforced;
static int cur;
static int others_read;	/* partitions read other than the named ESP */
static struct udevice nvme = { .driver = DM_DRIVER_GET(apple_nvme) };
static struct blk_desc disk = { .bdev = &nvme };

static size_t test_strlcpy(char *d, const char *s, size_t n)
{ snprintf(d, n, "%s", s); return strlen(s); }
#define strlcpy test_strlcpy
/* board.c reports the choice with debug(); show it here */
#define debug printf
static bool has(int p, char c) { return strchr(pflags[p - 1], c); }
static bool of_machine_is_compatible(const char *s) { return false; }
static ofnode ofnode_path(const char *s) { return 1; }
static bool ofnode_valid(ofnode n) { return n; }
static const char *ofnode_get_property(ofnode n, const char *s, int *len)
{
	const char *value = NULL;

	if (!strcmp(s, "aurora,efi-system-partition"))
		value = named;
	else if (!strcmp(s, "asahi,efi-system-partition"))
		value = legacy;
	if (len)
		*len = value ? strlen(value) + 1 : 0;
	return value;
}
static void nvme_scan_namespace(void) {}
static struct blk_desc *blk_get_devnum_by_uclass_id(int id, int devnum)
{ return devnum ? NULL : &disk; }
static struct udevice *dev_get_parent(struct udevice *d) { return d; }
static int part_get_info(struct blk_desc *d, int p, struct disk_partition *info)
{
	if (p > nparts)
		return -1;
	strlcpy(info->uuid, pid[p - 1], sizeof(info->uuid));
	info->bootable = has(p, 'E') ? PART_EFI_SYSTEM_PARTITION : 0;
	return 0;
}
static int fs_set_blk_dev_with_part(struct blk_desc *d, int p)
{
	const char *want = named ? named : legacy;

	if (!want || strcasecmp(want, pid[p - 1]))
		others_read++;
	cur = has(p, 'R') ? p : 0;
	return cur ? 0 : -1;
}
static void fs_close(void) { cur = 0; }
static int fs_exists(const char *path)
{
	int p = cur;

	fs_close();
	if (!p)
		return 0;
	if (!strcmp(path, "EFI/BOOT/BOOTAA64.EFI"))
		return has(p, 'L');
	if (!strcmp(path, "vendorfw/firmware.cpio"))
		return has(p, 'V');
	if (!strcmp(path, "aurora/install-ids"))
		return has(p, 'I');
	return 0;
}
''' + '@PRODUCTION@' + r'''
static bool apple_boot_enforced(void) { return enforced; }

int main(int argc, char **argv)
{
	const char *devpart;

	while (argc > 1 && argv[1][0] == '-' && argv[1][1] == '-') {
		if (!strcmp(argv[1], "--other-nvme")) {
			nvme.driver = DM_DRIVER_GET(other_nvme);
			argc--;
			argv++;
		} else if (!strcmp(argv[1], "--enforced")) {
			enforced = true;
			argc--;
			argv++;
		} else if (!strcmp(argv[1], "--legacy") && argc > 2) {
			legacy = argv[2];
			argc -= 2;
			argv += 2;
		} else {
			fprintf(stderr, "unknown option %s\n", argv[1]);
			return 2;
		}
	}
	if (argc < 2)
		return 2;
	named = strcmp(argv[1], "-") ? argv[1] : NULL;
	for (nparts = 0; nparts + 2 < argc; nparts++) {
		pid[nparts] = argv[nparts + 2];
		pflags[nparts] = strchr(pid[nparts], ':');
		*pflags[nparts]++ = '\0';
	}
	devpart = asahi_esp_devpart();
	if (enforced) {
		char efi[16] = "-";

		if (efi_system_partition.uclass_id != UCLASS_INVALID)
			snprintf(efi, sizeof(efi), "%x:%x",
				 efi_system_partition.devnum,
				 efi_system_partition.part);
		printf("ENFORCED efi=%s others_read=%d\n", efi, others_read);
	}
	printf("RESULT devpart=%s moved=%d uuid=%s\n", devpart[0] ? devpart : "-",
	       asahi_esp_moved, asahi_esp_moved ? asahi_esp_uuid : "-");
	return 0;
}
'''

# UUIDs for the partitions of the test disks.
STUB = '11111111-1111-1111-1111-111111111111'
OS_A = '22222222-2222-2222-2222-222222222222'
OS_B = '33333333-3333-3333-3333-333333333333'
GONE = '44444444-4444-4444-4444-444444444444'
ROOT = '55555555-5555-5555-5555-555555555555'

CASES = [
    # Usual Mac: the named ESP has the EFI loader.
    ('named-loader', OS_A, [f'{OS_A}:ERLV', f'{ROOT}:R'],
     '0:1', False, None),
    # Two installs; the named one has the loader.
    ('named-loader-side-by-side', OS_B, [f'{OS_A}:ERLV', f'{OS_B}:ERLV'],
     '0:2', False, None),
    # The named install has no EFI loader (say an extlinux install) next
    # to an EFI install: never boot the other install.
    ('named-no-loader', OS_A, [f'{OS_A}:ERV', f'{OS_B}:ERLV'],
     '0:1', False, None),
    # J616s: Stage 1 names the AURORA stub ESP, which holds only Stage 2;
    # Fedora has its own ESP.
    ('j616s-stub', STUB, [f'{STUB}:ER', f'{OS_A}:ERLV', f'{ROOT}:R'],
     '0:2', True, OS_A),
    # A stub next to two installs: refuse to guess.
    ('stub-two-installs', STUB, [f'{STUB}:ER', f'{OS_A}:ERLV', f'{OS_B}:ERLV'],
     '0:1', False, None),
    # A stub and nothing with a loader: the stub, as before.
    ('stub-alone', STUB, [f'{STUB}:ER', f'{ROOT}:R'],
     '0:1', False, None),
    # The named ESP is not on the disk: never another installation's ESP,
    # however many have a loader.
    ('named-absent-one', GONE, [f'{STUB}:ER', f'{OS_A}:ERLV'],
     '-', False, None),
    ('named-absent-two', GONE, [f'{OS_A}:ERLV', f'{OS_B}:ERLV'],
     '-', False, None),
    # The named ESP cannot be read: still ours, so the boot fails on it
    # rather than starting the other installation.
    ('named-unreadable-one', OS_A, [f'{OS_A}:ELV', f'{OS_B}:ERLV'],
     '0:1', False, None),
    ('named-unreadable-two', OS_A,
     [f'{OS_A}:ELV', f'{OS_B}:ERLV', f'{STUB}:ERLV'],
     '0:1', False, None),
    # An ESP with only aurora/install-ids belongs to its installation: not
    # a Stage 2 stub, even with exactly one other loader on the disk.
    ('named-install-ids', OS_A, [f'{OS_A}:ERI', f'{OS_B}:ERLV'],
     '0:1', False, None),
    # Nothing named (m1n1 kboot over the tether): one ESP with a loader.
    ('none-named-one', '-', [f'{STUB}:ER', f'{OS_A}:ERLV'],
     '0:2', True, OS_A),
    # Nothing named and two installations: refuse to guess.
    ('none-named-two', '-', [f'{OS_A}:ERLV', f'{OS_B}:ERLV'],
     '-', False, None),
    # Nothing named, one ESP without a loader: that ESP, as before.
    ('none-named-single-esp', '-', [f'{OS_A}:ERV', f'{ROOT}:R'],
     '0:1', False, None),
    # Nothing named, two ESPs without a loader: refuse to guess.
    ('none-named-two-no-loader', '-', [f'{OS_A}:ERV', f'{OS_B}:ERV'],
     '-', False, None),
    # Matching ignores UUID case, as before.
    ('named-upper-case', OS_B.upper(), [f'{OS_A}:ERLV', f'{OS_B}:ERLV'],
     '0:2', False, None),
    # No ESP at all.
    ('no-esp', OS_A, [f'{ROOT}:R'], '-', False, None),
]


@pytest.fixture(scope='module')
def esp_binary(tmp_path_factory):
    repo = Path(__file__).resolve().parents[3]
    source = (repo / 'arch/arm/mach-apple/board.c').read_text()
    start = source.index('#define ASAHI_EFI_LOADER')
    production = source[start:source.index('const char *env_fat_get_intf(void)', start)]
    # Compile the same UUID validator as the extracted /chosen reader.
    lib = (repo / 'lib/uuid.c').read_text()
    start = lib.index('int uuid_str_valid(')
    production = lib[start:lib.index('\n}', start) + 2] + '\n' + production
    tmp = tmp_path_factory.mktemp('apple-esp')
    c = tmp / 'apple-esp.c'
    c.write_text(HARNESS.replace('@PRODUCTION@', production))
    binary = tmp / 'apple-esp'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-Wno-unused-parameter', '-Wno-unused-function',
                    str(c), '-o', str(binary)], check=True)
    return binary


@pytest.mark.parametrize('name,named,parts,devpart,moved,uuid', CASES,
                         ids=[c[0] for c in CASES])
def test_apple_esp_choice(esp_binary, name, named, parts, devpart, moved, uuid):
    out = subprocess.run([str(esp_binary), named] + parts, check=True,
                         capture_output=True, text=True).stdout
    result = out.splitlines()[-1]
    assert result == (f'RESULT devpart={devpart} moved={int(moved)} '
                      f'uuid={uuid if moved else "-"}'), out
    # Every choice other than the plain named ESP says what it saw.
    if devpart != '-' and not (named != '-' and name.startswith('named-loader')):
        assert out.startswith('ESP: named ESP '), out
    if moved:
        assert 'telling the OS' in out, out


def test_non_apple_nvme_is_ignored(esp_binary):
    out = subprocess.run([str(esp_binary), '--other-nvme', OS_A, f'{OS_A}:ERLV'],
                         check=True, capture_output=True, text=True).stdout
    assert out.strip() == 'RESULT devpart=- moved=0 uuid=-'


@pytest.mark.parametrize('aurora,legacy,expected', [
    (OS_B, OS_A, '0:2'),
    (GONE, OS_B, '0:2'),
    ('-', OS_B, '0:2'),
    ('bad', OS_B, '0:2'),
    ('z' + OS_A[1:], OS_B, '0:2'),
])
def test_chosen_esp_precedence(esp_binary, aurora, legacy, expected):
    out = subprocess.run([str(esp_binary), '--legacy', legacy, aurora,
                          f'{aurora if aurora.startswith("z") else OS_A}:ERLV',
                          f'{OS_B}:ERLV'], check=True,
                         capture_output=True, text=True).stdout
    assert out.splitlines()[-1] == f'RESULT devpart={expected} moved=0 uuid=-', out


ENFORCED_CASES = [
    # Under an enforcing chain, the named ESP still boots when present.
    ('named-loader', OS_A, [f'{OS_A}:ERLV', f'{ROOT}:R'], '0:1'),
    ('named-loader-side-by-side', OS_B, [f'{OS_A}:ERLV', f'{OS_B}:ERLV'], '0:2'),
    ('named-no-loader', OS_A, [f'{OS_A}:ERV', f'{OS_B}:ERLV'], '0:1'),
    # A stub or cleared named ESP never moves to another ESP or rewrites /chosen.
    ('j616s-stub-no-move', STUB, [f'{STUB}:ER', f'{OS_A}:ERLV', f'{ROOT}:R'], '0:1'),
    ('stub-two-installs', STUB, [f'{STUB}:ER', f'{OS_A}:ERLV', f'{OS_B}:ERLV'], '0:1'),
    ('named-absent-one', GONE, [f'{STUB}:ER', f'{OS_A}:ERLV'], '-'),
    ('named-unreadable-one', OS_A, [f'{OS_A}:ELV', f'{OS_B}:ERLV'], '0:1'),
    # No ESP named in /chosen: refuse to guess any ESP under enforcement.
    ('none-named-one-refused', '-', [f'{STUB}:ER', f'{OS_A}:ERLV'], '-'),
    ('none-named-single-esp-refused', '-', [f'{OS_A}:ERV', f'{ROOT}:R'], '-'),
    ('named-upper-case', OS_B.upper(), [f'{OS_A}:ERLV', f'{OS_B}:ERLV'], '0:2'),
]


@pytest.mark.parametrize('name,named,parts,devpart', ENFORCED_CASES,
                         ids=[c[0] for c in ENFORCED_CASES])
def test_apple_esp_choice_enforced(esp_binary, name, named, parts, devpart):
    out = subprocess.run([str(esp_binary), '--enforced', named] + parts,
                         check=True, capture_output=True, text=True).stdout
    result = out.splitlines()[-1]
    assert result == f'RESULT devpart={devpart} moved=0 uuid=-', out
    assert 'telling the OS' not in out, out
    # EFI sees the same ESP or none, and no other ESP's file system is read.
    assert f'ENFORCED efi={devpart} others_read=0\n' in out, out


@pytest.mark.parametrize('aurora,legacy,expected', [
    (OS_B, OS_A, '0:2'),
    (GONE, OS_B, '-'),
    ('bad', OS_B, '-'),
    ('z' + OS_A[1:], OS_B, '-'),
    ('-', OS_B, '0:2'),
])
def test_chosen_esp_precedence_enforced(esp_binary, aurora, legacy, expected):
    out = subprocess.run([str(esp_binary), '--enforced', '--legacy', legacy,
                          aurora,
                          f'{aurora if aurora.startswith("z") else OS_A}:ERLV',
                          f'{OS_B}:ERLV'], check=True,
                         capture_output=True, text=True).stdout
    assert out.splitlines()[-1] == f'RESULT devpart={expected} moved=0 uuid=-', out


def test_legacy_stub_does_not_move_when_enforced(esp_binary):
    out = subprocess.run([str(esp_binary), '--enforced', '--legacy', STUB, '-',
                          f'{STUB}:ER', f'{OS_A}:ERLV'], check=True,
                         capture_output=True, text=True).stdout
    assert out.splitlines()[-1] == 'RESULT devpart=0:1 moved=0 uuid=-', out
    assert 'telling the OS' not in out, out
