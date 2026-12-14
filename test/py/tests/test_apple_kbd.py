# SPDX-License-Identifier: GPL-2.0+
"""Host unit tests for Apple HID keyboard handling and U-Boot input bounds."""
from pathlib import Path
import subprocess

import pytest


def _strip_includes(text: str) -> str:
    return '\n'.join(
        line for line in text.splitlines() if not line.startswith('#include')
    )


def _build_harness(repo: Path) -> str:
    input_h = _strip_includes((repo / 'include/input.h').read_text())
    input_c = _strip_includes((repo / 'drivers/input/input.c').read_text())
    apple_h = _strip_includes((repo / 'drivers/input/apple_kbd.h').read_text())
    apple_c = _strip_includes((repo / 'drivers/input/apple_kbd.c').read_text())

    preamble = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <linux/input.h>
#undef _INPUT_H

typedef unsigned char uchar;
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef unsigned long ulong;

#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define BIT(n) (1U << (n))
#define debug(...) ((void)0)
#define CONFIG_IS_ENABLED(x) 0
#define OVERWRITE_CONSOLE 0

struct udevice {
	int dummy;
};

struct stdio_dev {
	char name[16];
};

static ulong fake_ms = 1000;

static ulong get_timer(ulong base)
{
	return fake_ms - base;
}

static int stdio_register(struct stdio_dev *dev)
{
	(void)dev;
	return 0;
}

static const char *env_get(const char *name)
{
	(void)name;
	return NULL;
}

static int console_assign(FILE *file, const char *devname)
{
	(void)file;
	(void)devname;
	return 0;
}

static void *memscan(const void *addr, int c, size_t size)
{
	void *found = memchr(addr, c, size);

	return found ? found : (u8 *)addr + size;
}
'''

    tests = r'''
static void init_kbd(struct input_config *input, struct apple_kbd_priv *priv)
{
	memset(priv, 0, sizeof(*priv));
	assert(input_init(input, 0) == 0);
	assert(input_add_tables(input, false) == 0);
}

static int drain_chars(struct input_config *input, char *buf, size_t max_len)
{
	int n = 0;

	while (input_tstc(input) && (size_t)n < max_len)
		buf[n++] = (char)input_getc(input);
	return n;
}

static bool has_prev_keycode(const struct input_config *input, int code)
{
	int i;

	for (i = 0; i < input->num_prev_keycodes; i++) {
		if (input->prev_keycodes[i] == code)
			return true;
	}
	return false;
}

static int test_chord_six_keys_plus_modifiers(void)
{
	struct input_config input;
	struct apple_kbd_priv priv;
	struct apple_kbd_report r = {
		.reportid = 0x01,
		.modifiers = HID_MOD_LEFTCTRL | HID_MOD_LEFTSHIFT |
			     HID_MOD_LEFTALT | HID_MOD_LEFTGUI,
		/* HID usages 0x04..0x09 = A..F */
		.keycode = { 0x04, 0x05, 0x06, 0x07, 0x08, 0x09 },
	};
	struct apple_kbd_report empty = { .reportid = 0x01 };

	init_kbd(&input, &priv);
	assert(apple_kbd_handle_report(&input, &priv, &r, sizeof(r)) == 1);
	assert(input.num_prev_keycodes == 10);
	assert(has_prev_keycode(&input, KEY_LEFTCTRL));
	assert(has_prev_keycode(&input, KEY_LEFTSHIFT));
	assert(has_prev_keycode(&input, KEY_LEFTALT));
	assert(has_prev_keycode(&input, KEY_LEFTMETA));
	assert(has_prev_keycode(&input, KEY_A));
	assert(has_prev_keycode(&input, KEY_F));

	assert(apple_kbd_handle_report(&input, &priv, &empty, sizeof(empty)) == 1);
	assert(input.num_prev_keycodes == 0);
	return 0;
}

static int test_release_last_key_no_vla_ub(void)
{
	struct input_config input;
	struct apple_kbd_priv priv;
	struct apple_kbd_report press = {
		.reportid = 0x01,
		.keycode = { 0x04, 0, 0, 0, 0, 0 },
	};
	struct apple_kbd_report release = { .reportid = 0x01 };
	char out[16];

	init_kbd(&input, &priv);
	assert(apple_kbd_handle_report(&input, &priv, &press, sizeof(press)) == 1);
	assert(drain_chars(&input, out, sizeof(out)) == 1);
	assert(out[0] == 'a');
	assert(input.num_prev_keycodes == 1);

	assert(apple_kbd_handle_report(&input, &priv, &release, sizeof(release)) == 1);
	assert(input.num_prev_keycodes == 0);
	assert(drain_chars(&input, out, sizeof(out)) == 0);
	return 0;
}

static int test_no_phantom_keycodes(void)
{
	struct input_config input;
	struct apple_kbd_priv priv;
	/*
	 * Transition from 5 keys + 0x00 padding to 6 keys, plus unmapped
	 * usage 0x32 (0xff in hid_kbd_keymap) and out-of-range usage 0xff.
	 */
	struct apple_kbd_report r1 = {
		.reportid = 0x01,
		.keycode = { 0x04, 0x05, 0x06, 0x07, 0x08, 0x00 },
	};
	struct apple_kbd_report r2 = {
		.reportid = 0x01,
		.keycode = { 0x04, 0x05, 0x06, 0x07, 0x08, 0x09 },
	};
	struct apple_kbd_report r3 = {
		.reportid = 0x01,
		.keycode = { 0x32, 0xff, 0x00, 0x00, 0x00, 0x00 },
	};

	init_kbd(&input, &priv);
	assert(apple_kbd_handle_report(&input, &priv, &r1, sizeof(r1)) == 1);
	assert(input.num_prev_keycodes == 5);
	assert(!has_prev_keycode(&input, KEY_RESERVED));
	assert(!has_prev_keycode(&input, 0xff));

	assert(apple_kbd_handle_report(&input, &priv, &r2, sizeof(r2)) == 1);
	assert(input.num_prev_keycodes == 6);
	assert(!has_prev_keycode(&input, KEY_RESERVED));

	assert(apple_kbd_handle_report(&input, &priv, &r3, sizeof(r3)) == 1);
	assert(input.num_prev_keycodes == 0);
	assert(!has_prev_keycode(&input, KEY_RESERVED));
	assert(!has_prev_keycode(&input, 0xff));
	return 0;
}

static int test_hid_error_rollover(void)
{
	struct input_config input;
	struct apple_kbd_priv priv;
	struct apple_kbd_report held = {
		.reportid = 0x01,
		.modifiers = HID_MOD_LEFTSHIFT,
		.keycode = { 0x04, 0x05, 0, 0, 0, 0 },
	};
	struct apple_kbd_report rollover = {
		.reportid = 0x01,
		.modifiers = 0,
		.keycode = { 0x01, 0x01, 0x01, 0x01, 0x01, 0x01 },
	};
	struct apple_kbd_report after = {
		.reportid = 0x01,
		.modifiers = 0,
		.keycode = { 0x05, 0x06, 0, 0, 0, 0 },
	};
	char out[16];

	init_kbd(&input, &priv);
	assert(apple_kbd_handle_report(&input, &priv, &held, sizeof(held)) == 1);
	assert(drain_chars(&input, out, sizeof(out)) == 2);
	assert(out[0] == 'A' && out[1] == 'B');

	/* Rollover must preserve held A/B, drop Shift, and never inject 0xff. */
	assert(apple_kbd_handle_report(&input, &priv, &rollover, sizeof(rollover)) == 1);
	assert(has_prev_keycode(&input, KEY_A));
	assert(has_prev_keycode(&input, KEY_B));
	assert(!has_prev_keycode(&input, KEY_LEFTSHIFT));
	assert(!has_prev_keycode(&input, 0xff));
	assert(drain_chars(&input, out, sizeof(out)) == 0);

	/* Releasing A and pressing C now emits lowercase 'c' (B still held). */
	assert(apple_kbd_handle_report(&input, &priv, &after, sizeof(after)) == 1);
	assert(!has_prev_keycode(&input, KEY_A));
	assert(has_prev_keycode(&input, KEY_B));
	assert(has_prev_keycode(&input, KEY_C));
	assert(drain_chars(&input, out, sizeof(out)) == 1);
	assert(out[0] == 'c');
	return 0;
}

static int test_duplicates_and_release_before_press(void)
{
	struct input_config input;
	struct apple_kbd_priv priv;
	struct apple_kbd_report dup = {
		.reportid = 0x01,
		.keycode = { 0x04, 0x04, 0x04, 0, 0, 0 },
	};
	struct apple_kbd_report six1 = {
		.reportid = 0x01,
		.keycode = { 0x04, 0x05, 0x06, 0x07, 0x08, 0x09 },
	};
	struct apple_kbd_report six2 = {
		.reportid = 0x01,
		.keycode = { 0x0a, 0x0b, 0x0c, 0x0d, 0x0e, 0x0f },
	};
	char out[16];

	init_kbd(&input, &priv);
	assert(apple_kbd_handle_report(&input, &priv, &dup, sizeof(dup)) == 1);
	assert(input.num_prev_keycodes == 1);
	assert(drain_chars(&input, out, sizeof(out)) == 1 && out[0] == 'a');

	/* Replacing all 6 keys at once releases old ones before pressing new ones. */
	assert(apple_kbd_handle_report(&input, &priv, &six1, sizeof(six1)) == 1);
	drain_chars(&input, out, sizeof(out));
	assert(apple_kbd_handle_report(&input, &priv, &six2, sizeof(six2)) == 1);
	assert(input.num_prev_keycodes == 6);
	assert(drain_chars(&input, out, sizeof(out)) == 6);
	assert(memcmp(out, "ghijkl", 6) == 0);
	return 0;
}

static int test_input_bounds_and_null_guards(void)
{
	struct input_config input;
	struct apple_kbd_priv priv;
	struct apple_kbd_report r = { .reportid = 0x01 };
	struct apple_kbd_report wrong_id = { .reportid = 0x02 };
	int many[INPUT_BUFFER_LEN + 4];
	int i;

	init_kbd(&input, &priv);

	/* NULL and short reports fail cleanly. */
	assert(apple_kbd_handle_report(NULL, &priv, &r, sizeof(r)) == -1);
	assert(apple_kbd_handle_report(&input, NULL, &r, sizeof(r)) == -1);
	assert(apple_kbd_handle_report(&input, &priv, NULL, sizeof(r)) == -1);
	assert(apple_kbd_handle_report(&input, &priv, &r, sizeof(r) - 1) == -1);
	assert(apple_kbd_handle_report(&input, &priv, &wrong_id, sizeof(wrong_id)) == 0);

	/* Out-of-bounds keycode counts must be rejected without overflowing prev_keycodes. */
	for (i = 0; i < (int)ARRAY_SIZE(many); i++)
		many[i] = KEY_A + i;
	assert(input_send_keycodes(&input, many, INPUT_BUFFER_LEN + 1) == -1);
	assert(input_send_keycodes(&input, many, -1) == -1);
	assert(input_send_keycodes(NULL, many, 1) == -1);
	assert(input_add_keycode(NULL, KEY_A, false) == -1);

	/* Filling prev_keycodes to INPUT_BUFFER_LEN works; 17th key returns -1 cleanly. */
	for (i = 0; i < INPUT_BUFFER_LEN; i++)
		assert(input_add_keycode(&input, KEY_1 + i, false) >= 0);
	assert(input.num_prev_keycodes == INPUT_BUFFER_LEN);
	assert(input_add_keycode(&input, KEY_SPACE, false) == -1);
	assert(input.num_prev_keycodes == INPUT_BUFFER_LEN);

	/* Calling input_send_keycodes with zero xlate tables must return -1 safely. */
	assert(input_init(&input, 0) == 0);
	assert(input_send_keycodes(&input, many, 1) == -1);
	return 0;
}

int main(int argc, char **argv)
{
	if (argc != 2)
		return 2;
	if (!strcmp(argv[1], "chord"))
		return test_chord_six_keys_plus_modifiers();
	if (!strcmp(argv[1], "release"))
		return test_release_last_key_no_vla_ub();
	if (!strcmp(argv[1], "phantom"))
		return test_no_phantom_keycodes();
	if (!strcmp(argv[1], "rollover"))
		return test_hid_error_rollover();
	if (!strcmp(argv[1], "dup_and_order"))
		return test_duplicates_and_release_before_press();
	if (!strcmp(argv[1], "bounds_and_null"))
		return test_input_bounds_and_null_guards();
	return 2;
}
'''
    return '\n'.join([preamble, input_h, input_c, apple_h, apple_c, tests])


@pytest.fixture(scope='module')
def kbd_binary(tmp_path_factory):
    repo = Path(__file__).resolve().parents[3]
    tmp = tmp_path_factory.mktemp('apple_kbd')
    src = tmp / 'apple_kbd_test.c'
    exe = tmp / 'apple_kbd_test'
    src.write_text(_build_harness(repo))
    subprocess.run(
        [
            'cc',
            '-std=gnu11',
            '-O1',
            '-g',
            '-fno-omit-frame-pointer',
            '-fsanitize=address,undefined',
            '-fno-sanitize-recover=all',
            '-Wall',
            '-Wextra',
            '-Wno-unused-parameter',
            '-Wno-sign-compare',
            '-Werror',
            str(src),
            '-o',
            str(exe),
        ],
        check=True,
    )
    return exe


@pytest.mark.parametrize(
    'case',
    [
        'chord',
        'release',
        'phantom',
        'rollover',
        'dup_and_order',
        'bounds_and_null',
    ],
)
def test_apple_kbd(kbd_binary, case):
    res = subprocess.run([str(kbd_binary), case], capture_output=True, text=True)
    assert res.returncode == 0, (
        f'case={case} rc={res.returncode}\n'
        f'stdout:\n{res.stdout}\nstderr:\n{res.stderr}'
    )
