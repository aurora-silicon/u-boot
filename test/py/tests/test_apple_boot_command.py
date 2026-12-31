# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Host-check the Apple boot command: only this installation's ESP boots.

Several installations can share one disk, each with its own ESP. The boot
command must start only the ESP the boot loader named (fw_dev_part), on every
Mac and in every Apple configuration, and never a generic scan that starts
the first boot loader on the disk.

This test compiles apple_efi_late_init() and its environment tables from
board.c with a stub environment, for the configurations the Apple builds
use, then runs the resulting bootcmd in a small interpreter of the hush
subset these commands use, against a disk with two installations.  The
interpreter follows U-Boot's old hush parser where it matters here: an
apostrophe opens a single-quoted string, and an unclosed one is a syntax
error that runs nothing.
"""
from pathlib import Path
import re
import subprocess

import pytest

from test_apple_esp_choice import (  # pylint: disable=unused-import
    esp_binary, OS_A, OS_B, STUB, GONE, ROOT)

REPO = Path(__file__).resolve().parents[3]

HARNESS = r'''
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "bootcfg.h"
#define ARRAY_SIZE(x) (sizeof(x) / sizeof((x)[0]))
#define IS_ENABLED(option) (option)
typedef unsigned long long u64;
typedef int ofnode;

static char *names[64], *values[64];
static int nvars;

static const char *env_get(const char *name)
{
	for (int i = 0; i < nvars; i++)
		if (!strcmp(names[i], name))
			return values[i];
	return NULL;
}

static int env_set(const char *name, const char *value)
{
	for (int i = 0; i < nvars; i++)
		if (!strcmp(names[i], name)) {
			values[i] = strdup(value);
			return 0;
		}
	names[nvars] = strdup(name);
	values[nvars++] = strdup(value);
	return 0;
}

static ofnode ofnode_path(const char *path) { return 0; }
static bool ofnode_valid(ofnode node) { return node; }
static const char *ofnode_read_string(ofnode node, const char *prop)
{ return NULL; }
static int ofnode_read_u64(ofnode node, const char *prop, u64 *val)
{ return -1; }
''' + '@PRODUCTION@' + r'''
/* argv: name=value pairs of a saved environment, before late init. */
int main(int argc, char **argv)
{
	env_set("bootcmd", CONFIG_BOOTCOMMAND);
	for (int i = 1; i < argc; i++) {
		char *eq = strchr(argv[i], '=');

		*eq = '\0';
		env_set(argv[i], eq + 1);
	}
	apple_efi_late_init();
	for (int i = 0; i < nvars; i++)
		printf("%s=%s\n", names[i], values[i]);
	return 0;
}
'''


def defconfig_value(text, name):
    """CONFIG_<name> from a defconfig or fragment, as the C string or int."""
    value = None
    for line in text.splitlines():
        if line.startswith(f'CONFIG_{name}='):
            value = line.split('=', 1)[1]
        elif line == f'# CONFIG_{name} is not set':
            value = 'n'
    return value


def apple_configs():
    """The Apple build configurations: defconfig plus any fragment."""
    m1 = (REPO / 'configs/apple_m1_defconfig').read_text()
    secboot = (REPO / 'configs/apple_secboot.config').read_text()
    j873 = (REPO / 'configs/apple_j873_defconfig').read_text()
    return {
        'apple_m1': m1,
        'apple_m1+secboot': m1 + '\n' + secboot,
        'apple_j873': j873,
        # A build without UEFI Secure Boot.
        'apple_m1-nosecboot': m1 + '\n# CONFIG_EFI_SECURE_BOOT is not set\n',
    }


@pytest.fixture(scope='module', params=sorted(apple_configs()))
def late_init(request, tmp_path_factory):
    name = request.param
    text = apple_configs()[name]
    source = (REPO / 'arch/arm/mach-apple/board.c').read_text()
    start = source.index('/*\n * Aurora Silicon boot flow')
    end = source.index('\n}\n', source.index('static void apple_efi_late_init(void)'))
    production = source[start:end + 3]
    tmp = tmp_path_factory.mktemp('apple-boot-' + name.replace('+', '-'))
    secure = defconfig_value(text, 'EFI_SECURE_BOOT') == 'y'
    (tmp / 'bootcfg.h').write_text(
        f'#define CONFIG_BOOTCOMMAND {defconfig_value(text, "BOOTCOMMAND")}\n'
        f'#define CONFIG_BOOTDELAY {defconfig_value(text, "BOOTDELAY") or 2}\n'
        f'#define CONFIG_EFI_SECURE_BOOT {int(secure)}\n')
    c = tmp / 'apple-boot.c'
    c.write_text(HARNESS.replace('@PRODUCTION@', production))
    binary = tmp / 'apple-boot'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-Wno-unused-parameter', '-Wno-unused-function',
                    '-Wno-sign-compare', '-I', str(tmp), str(c), '-o', str(binary)], check=True)

    def run(*saved):
        out = subprocess.run([str(binary)] + list(saved), check=True,
                             capture_output=True, text=True).stdout
        return dict(line.split('=', 1) for line in out.splitlines())

    run.name = name
    run.secure = secure
    run.bootdelay = int(defconfig_value(text, 'BOOTDELAY') or 2)
    return run


class HushError(Exception):
    """A command string old hush refuses to parse."""


class Stop(Exception):
    """Control left U-Boot: an OS started, or the machine reset."""

    def __init__(self, what):
        super().__init__(what)
        self.what = what


def tokenize(text):
    """Words and operators, as old hush splits them."""
    tokens, word, quoted, have, i = [], '', False, False, 0
    while i < len(text):
        ch = text[i]
        if ch == '\'':
            # Old hush ends a single-quoted string only at the next one;
            # without it, the whole command is a syntax error.
            end = text.find('\'', i + 1)
            if end < 0:
                raise HushError('syntax error')
            word += text[i + 1:end].replace('$', '\0')
            have, i = True, end + 1
            continue
        if ch == '"':
            quoted, have = not quoted, True
        elif quoted:
            word += ch
        elif ch in ' \t;&|':
            if have:
                tokens.append(word)
            word, have = '', False
            if ch == ';':
                tokens.append(';')
            elif text[i:i + 2] in ('&&', '||'):
                tokens.append(text[i:i + 2])
                i += 1
            elif ch in '&|':
                raise HushError('unsupported operator ' + ch)
        else:
            word += ch
            have = True
        i += 1
    if quoted:
        raise HushError('syntax error')
    if have:
        tokens.append(word)
    return tokens


def parse_list(tokens, pos, ends):
    """A list of and-or chains up to one of the words in ends."""
    items = []
    while pos < len(tokens) and tokens[pos] not in ends:
        if tokens[pos] == ';':
            pos += 1
            continue
        chain, pos = parse_chain(tokens, pos)
        items.append(chain)
    return items, pos


def parse_chain(tokens, pos):
    chain, op = [], None
    while True:
        if tokens[pos] == 'if':
            node, pos = parse_if(tokens, pos + 1)
        else:
            words = []
            while pos < len(tokens) and tokens[pos] not in (';', '&&', '||'):
                words.append(tokens[pos])
                pos += 1
            node = ('cmd', words)
        chain.append((op, node))
        if pos < len(tokens) and tokens[pos] in ('&&', '||'):
            op = tokens[pos]
            pos += 1
            continue
        return chain, pos


def parse_if(tokens, pos):
    arms = []
    while True:
        cond, pos = parse_list(tokens, pos, ('then',))
        if pos >= len(tokens):
            raise HushError('syntax error: no then')
        body, pos = parse_list(tokens, pos + 1, ('elif', 'else', 'fi'))
        if pos >= len(tokens):
            raise HushError('syntax error: no fi')
        arms.append((cond, body))
        if tokens[pos] == 'elif':
            pos += 1
            continue
        other = []
        if tokens[pos] == 'else':
            other, pos = parse_list(tokens, pos + 1, ('fi',))
            if pos >= len(tokens):
                raise HushError('syntax error: no fi')
        return ('if', arms, other), pos + 1


class Uboot:
    """Runs boot commands against a disk: {part: set of file paths}."""

    def __init__(self, env, disk):
        self.env = dict(env)
        self.disk = disk
        self.out = []
        # A quiet boot: text goes to serial only until something ends it.
        self.quiet = True
        self.shown = []
        self.loaded = None
        self.scans = []

    def expand(self, word):
        word = re.sub(r'\$\{(\w+)\}|\$(\w+)',
                      lambda m: self.env.get(m.group(1) or m.group(2), ''),
                      word)
        return word.replace('\0', '$')

    def run_string(self, text):
        items, _ = parse_list(tokenize(text), 0, ())
        return self.run_list(items)

    def run_list(self, items):
        ret = 0
        for chain in items:
            ret = self.run_chain(chain)
        return ret

    def run_chain(self, chain):
        ret = 0
        for op, node in chain:
            if (op == '&&' and ret) or (op == '||' and not ret):
                continue
            ret = self.run_node(node)
        return ret

    def run_node(self, node):
        if node[0] == 'if':
            for cond, body in node[1]:
                if not self.run_list(cond):
                    return self.run_list(body)
            return self.run_list(node[2])
        return self.command([self.expand(w) for w in node[1]])

    def test(self, args):
        if '-a' in args:
            i = args.index('-a')
            return self.test(args[:i]) and self.test(args[i + 1:])
        if args[0] == '-n':
            return len(args) > 1 and args[1] != ''
        if args[0] == '-z':
            return len(args) < 2 or args[1] == ''
        raise HushError('unsupported test ' + ' '.join(args))

    def command(self, argv):
        if not argv:
            return 0
        cmd, args = argv[0], argv[1:]
        if cmd == 'echo':
            self.out.append(' '.join(args))
            if not self.quiet:
                self.shown.append(' '.join(args))
            return 0
        if cmd == 'aurora_show_text':
            self.quiet = False
            return 0
        if cmd == 'run':
            for name in args:
                if name not in self.env:
                    self.out.append(f'## Error: "{name}" not defined')
                    return 1
                ret = self.run_string(self.env[name])
            return ret
        if cmd == 'test':
            return 0 if self.test(args) else 1
        if cmd == 'setenv':
            if len(args) == 1:
                self.env.pop(args[0], None)
            else:
                self.env[args[0]] = ' '.join(args[1:])
            return 0
        if cmd == 'load':
            # load nvme <dev:part> <addr> <path>: only well-formed loads.
            if len(args) != 4 or args[0] != 'nvme' or ':' not in args[1]:
                self.out.append('load: bad arguments ' + ' '.join(args))
                return 1
            part = int(args[1].split(':')[1], 16)
            if args[3] not in self.disk.get(part, ()):
                return 1
            self.loaded = (part, args[3])
            self.env['filesize'] = '1000'
            return 0
        if cmd in ('bootefi', 'booti'):
            if self.loaded:
                raise Stop((cmd,) + self.loaded)
            return 1
        if cmd == 'bootflow':
            self.scans.append(' '.join(args))
            return 1
        if cmd == 'reset':
            raise Stop(('reset',))
        if cmd in ('sleep', 'usb'):
            return 0
        self.out.append(f"Unknown command '{cmd}'")
        return 1

    def autoboot(self):
        try:
            self.run_string(self.env['bootcmd'])
        except Stop as stop:
            return stop.what
        return None


LOADER = 'EFI/BOOT/BOOTAA64.EFI'
KERNEL = 'vmlinuz.efi'


def esp_for(esp_binary, named, parts):
    """fw_dev_part as board_late_init() sets it, from the ESP choice."""
    out = subprocess.run([str(esp_binary), named] + parts, check=True,
                         capture_output=True, text=True).stdout
    devpart = out.splitlines()[-1].split()[1].split('=')[1]
    return '' if devpart == '-' else devpart


def disk_of(parts):
    files = {}
    for i, part in enumerate(parts, 1):
        flags = part.split(':')[1]
        files[i] = {LOADER} if 'L' in flags else set()
        if 'K' in flags:
            files[i].add(KERNEL)
    return files


def boot(late_init, esp_binary, named, parts, *saved):
    env = late_init(*saved)
    env['fw_dev_part'] = esp_for(esp_binary, named, [p.replace('K', '')
                                                    for p in parts])
    env.update({'kernel_addr_r': '0x10000000', 'ramdisk_addr_r': '0x20000000',
                'fdtcontroladdr': '0x30000000'})
    uboot = Uboot(env, disk_of(parts))
    return uboot, uboot.autoboot()


def check_failed(late_init, uboot, booted):
    """Nothing started, the boot said so, and nothing else was tried."""
    assert not uboot.scans, uboot.out
    assert any(line.startswith('AURORA_UBOOT_BOOT_FAIL:') and
               'other installations are not tried' in line
               for line in uboot.out), uboot.out
    assert not any(line.startswith('Unknown command') for line in uboot.out)
    # The user can read it on the display, not only on a serial cable.
    assert any(line.startswith('AURORA_UBOOT_BOOT_FAIL:')
               for line in uboot.shown), uboot.shown
    assert any('Turn the Mac off' in line for line in uboot.shown), uboot.shown
    if late_init.bootdelay == -2:
        assert booted == ('reset',), uboot.out
    else:
        assert booted is None, uboot.out


# Another installation's ESP (p1, first on the disk) and ours (p2).
TWO = [f'{OS_B}:ERLV', f'{OS_A}:ERLV', f'{ROOT}:R']


def test_two_installs_boot_the_named_one(late_init, esp_binary):
    uboot, booted = boot(late_init, esp_binary, OS_A, TWO)
    assert booted == ('bootefi', 2, LOADER), uboot.out
    assert not uboot.scans


def test_two_installs_first_one_named(late_init, esp_binary):
    uboot, booted = boot(late_init, esp_binary, OS_B, TWO)
    assert booted == ('bootefi', 1, LOADER), uboot.out


def test_named_esp_without_loader_never_boots_the_other(late_init, esp_binary):
    uboot, booted = boot(late_init, esp_binary, OS_A,
                         [f'{OS_B}:ERLV', f'{OS_A}:ERV', f'{ROOT}:R'])
    check_failed(late_init, uboot, booted)
    assert '(0:2)' in ' '.join(uboot.out)


def test_named_esp_missing_loads_nothing(late_init, esp_binary):
    uboot, booted = boot(late_init, esp_binary, GONE, TWO)
    check_failed(late_init, uboot, booted)
    assert uboot.loaded is None


def test_single_install(late_init, esp_binary):
    uboot, booted = boot(late_init, esp_binary, OS_A,
                         [f'{OS_A}:ERLV', f'{ROOT}:R'])
    assert booted == ('bootefi', 1, LOADER), uboot.out
    assert uboot.quiet, 'a good boot must not show text'


def test_j616s_stage2_stub_beside_its_install(late_init, esp_binary):
    uboot, booted = boot(late_init, esp_binary, STUB,
                         [f'{STUB}:ER', f'{OS_A}:ERLV', f'{ROOT}:R'])
    assert booted == ('bootefi', 2, LOADER), uboot.out


@pytest.mark.parametrize('legacy', [
    'bootflow scan -b', 'bootflow scan -lb', 'run distro_bootcmd', ''])
def test_saved_scanning_bootcmd_is_replaced(late_init, esp_binary, legacy):
    # A uboot.env saved by an older U-Boot: its bootcmd scanned the disk,
    # and #144's aurora_boot did not parse in hush.
    old = ("run aurora_efi; echo AURORA_UBOOT_BOOT_FAIL: nothing on this "
           "installation's ESP (${fw_dev_part}) started; run aurora_rescue")
    uboot, booted = boot(late_init, esp_binary, OS_A,
                         [f'{OS_B}:ERLV', f'{OS_A}:ERV', f'{ROOT}:R'],
                         f'bootcmd={legacy}', f'aurora_boot={old}',
                         'aurora_boot_verified=bootflow scan -b')
    check_failed(late_init, uboot, booted)


def test_own_saved_bootcmd_stays(late_init):
    assert late_init('bootcmd=echo mine')['bootcmd'] == 'echo mine'


def test_fallback_only_from_own_esp(late_init, esp_binary):
    # No EFI loader on our ESP, but a fallback kernel on it: booti from
    # our ESP without Secure Boot; nothing under Secure Boot.
    parts = [f'{OS_B}:ERLVK', f'{OS_A}:ERVK', f'{ROOT}:R']
    uboot, booted = boot(late_init, esp_binary, OS_A, parts,
                         f'aurora_fallback_image={KERNEL}')
    if late_init.secure:
        check_failed(late_init, uboot, booted)
    else:
        assert booted == ('booti', 2, KERNEL), uboot.out


def test_usb_only_on_request(late_init, esp_binary):
    uboot, booted = boot(late_init, esp_binary, OS_A,
                         [f'{OS_A}:ERV', f'{ROOT}:R'])
    check_failed(late_init, uboot, booted)
    if late_init.bootdelay != -2:
        assert any('run aurora_usb' in line for line in uboot.out)
    # What the user types at the prompt: USB, and only USB, is scanned.
    uboot.run_string('run aurora_usb')
    assert uboot.scans == ['scan -b usb']


def test_every_policy_command_parses(late_init):
    env = late_init()
    for name, value in env.items():
        if name.startswith('aurora_') or name == 'bootcmd':
            parse_list(tokenize(value), 0, ())
    assert 'bootflow' not in env['bootcmd']
    assert 'distro' not in env['bootcmd']


def enforced_env():
    """The boot commands of the enforce policy, from board.c."""
    source = (REPO / 'arch/arm/mach-apple/board.c').read_text()
    start = source.index('enforced_env[][2] = {')
    table = source[start:source.index('\n};\n', start)]
    env = {}
    for name, value in re.findall(r'\{ "(\w+)",((?:\s*"(?:[^"\\]|\\.)*")+) \}',
                                  table):
        parts = re.findall(r'"((?:[^"\\]|\\.)*)"', value)
        env[name] = ''.join(parts).replace('\\"', '"')
    return env


@pytest.mark.parametrize('command, loader', [
    ('aurora_secure_boot', False), ('aurora_secure_boot', True),
    ('aurora_secure_nokeys', False)])
def test_enforced_boot_shows_why_it_resets(command, loader):
    env = enforced_env()
    env.update({'fw_dev_part': '0:1', 'kernel_addr_r': '0x10000000',
                'fdtcontroladdr': '0x30000000',
                'bootcmd': f'run {command}; reset'})
    uboot = Uboot(env, {1: {LOADER} if loader else set()})
    booted = uboot.autoboot()
    if loader:
        assert booted == ('bootefi', 1, LOADER), uboot.out
        assert uboot.quiet, 'a good boot must not show text'
        return
    assert booted == ('reset',), uboot.out
    assert not any(line.startswith('Unknown command') for line in uboot.out)
    assert any(line.startswith('AURORA_UBOOT_SECURE_FAIL:')
               for line in uboot.shown), uboot.shown


@pytest.mark.parametrize('name', sorted(apple_configs()))
def test_defconfig_bootcommand_does_not_scan(name):
    value = defconfig_value(apple_configs()[name], 'BOOTCOMMAND')
    assert value and 'bootflow scan' not in value and 'distro' not in value
    tokenize(value.encode().decode('unicode_escape')[1:-1])


def test_late_init_runs_on_every_mac():
    # M1/M2-like Macs (no helper kept running, no post-M4 NVMe, not J613)
    # took the generic scan before: the boot policy must not be gated.
    source = (REPO / 'arch/arm/mach-apple/board.c').read_text()
    start = source.index('int board_late_init(void)')
    body = source[start:source.index('\n}\n', start)]
    calls = [line for line in body.splitlines()
             if 'apple_efi_late_init()' in line]
    assert calls == ['\tapple_efi_late_init();'], calls
    previous = body[:body.index('\tapple_efi_late_init();')].rstrip()
    assert not previous.endswith(')'), 'apple_efi_late_init() is conditional'
