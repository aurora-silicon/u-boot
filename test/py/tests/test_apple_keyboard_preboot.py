# SPDX-License-Identifier: GPL-2.0+
"""Exercise the Apple board's USB preboot decision with actual flat trees."""

from pathlib import Path
import subprocess


def test_apple_keyboard_preboot(tmp_path):
    root = Path(__file__).resolve().parents[3]
    board = (root / 'arch/arm/mach-apple/board.c').read_text()
    start = board.index('static bool apple_has_keyboard_transport(')
    end = board.index('\n}', board.index('static void apple_typec_late_init(', start))
    source = board[start:end + 2]
    fdt = (root / 'lib/fdtdec.c').read_text()
    start = fdt.index('int fdtdec_get_is_enabled(')
    enabled = fdt[start:fdt.index('\n}', start) + 2]
    harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <string.h>
#include <libfdt.h>

typedef int ofnode;
static char blob[4096] __attribute__((aligned(8)));
#define ofnode_valid(n) ((n) >= 0)
#define ofnode_is_enabled(n) fdtdec_get_is_enabled(blob, n)
#define ofnode_get_parent(n) fdt_parent_offset(blob, n)
#define ofnode_for_each_compatible_node(n, c) \
    for ((n) = fdt_node_offset_by_compatible(blob, -1, (c)); (n) >= 0; \
         (n) = fdt_node_offset_by_compatible(blob, (n), (c)))
static const char *preboot;
static const char *env_get(const char *key)
{
    assert(!strcmp(key, "preboot"));
    return preboot;
}
static void env_set(const char *key, const char *value)
{
    assert(!strcmp(key, "preboot"));
    preboot = value;
}
''' + enabled + '\n' + source + r'''

static void check(const char *initial, const char *expected)
{
    preboot = initial;
    apple_typec_late_init();
    if (!expected)
        assert(!preboot);
    else
        assert(preboot && !strcmp(preboot, expected));
}

int main(void)
{
    const char *compat[] = {"apple,dockchannel-hid", "apple,spi-hid-transport"};

    for (int i = 0; i < 2; ++i) {
        assert(!fdt_create_empty_tree(blob, sizeof(blob)));
        check("usb start", "usb start");
        int bus = fdt_add_subnode(blob, 0, "bus");
        assert(bus >= 0);
        assert(!fdt_setprop_string(blob, bus, "status", "disabled"));
        int hid = fdt_add_subnode(blob, bus, "hid");
        assert(hid >= 0);
        assert(!fdt_setprop_string(blob, hid, "compatible", compat[i]));
        /* Desktop: the HID child inherits a disabled parent. */
        check("usb start", "usb start");
        assert(!fdt_delprop(blob, bus, "status"));
        check("usb start", "");
        check(NULL, NULL);
        check("usb start; echo custom", "usb start; echo custom");
        hid = fdt_path_offset(blob, "/bus/hid");
        assert(hid >= 0);
        assert(!fdt_setprop_string(blob, hid, "status", "disabled"));
        check("usb start", "usb start");
        /* Prepend a disabled match before a usable one. */
        assert(!fdt_delprop(blob, hid, "status"));
        hid = fdt_add_subnode(blob, bus, "first");
        assert(hid >= 0);
        assert(!fdt_setprop_string(blob, hid, "compatible", compat[i]));
        assert(!fdt_setprop_string(blob, hid, "status", "disabled"));
        check("usb start", "");
    }
}
'''
    c = tmp_path / 'preboot.c'
    binary = tmp_path / 'preboot'
    c.write_text(harness)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    str(c), '-lfdt', '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
