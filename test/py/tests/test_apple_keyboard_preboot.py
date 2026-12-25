# SPDX-License-Identifier: GPL-2.0+
"""Run the Apple preboot decision through the MTP command and input mux."""

from pathlib import Path
import subprocess


def test_apple_keyboard_preboot(tmp_path):
    root = Path(__file__).resolve().parents[3]
    board = (root / 'arch/arm/mach-apple/board.c').read_text()
    driver = (root / 'drivers/input/apple_mtp_kbd.c').read_text()

    def function(text, name):
        start = text.index(name)
        return text[start:text.index('\n}', start) + 2] + '\n'

    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
typedef unsigned long ulong;
typedef int ofnode;
struct cmd_tbl;
struct udevice { int node; };
struct stdio_dev { const char *name; struct udevice *priv; };
struct apple_mtp_kbd_priv { bool ready; };
struct keyboard_priv { int input; };
static struct udevice helper, kbd;
static struct stdio_dev serial = {"serial", NULL}, spi = {"spikbd", NULL};
static struct stdio_dev mtp = {"mtpkbd", &kbd}, other = {"mtpkbd", &helper};
static struct stdio_dev *mux[2] = {&serial, &serial};
static struct apple_mtp_kbd_priv state;
static struct keyboard_priv keyboard;
static const char *preboot;
static bool respond;
static int probe_error, mux_error, checks, marks, commands;
#define CONFIG_IS_ENABLED(x) 1
#undef stdin
#define stdin 0
#define stdio_devices mux
#define IS_ENABLED(x) 1
#define CMD_RET_FAILURE 1
#define CMD_RET_USAGE 2
#define CMD_RET_SUCCESS 0
#define MTP_STARTUP_WAIT_MS 3
#define for_each_console_dev(i, file, d) for (i = 0; i < 2 && (d = mux[i]); i++)
#define ofnode_for_each_compatible_node(n, c) for (n = 1; n; n = 0)
#define ofnode_is_enabled(n) ((n) == 1)
#define apple_rtkit_helper_allowed(n) ((n) == 1)
#define apple_mtp_input(n) ((n) + 1)
#define ofnode_valid(n) ((n) > 0)
#define ofnode_null() 0
#define apple_mtp_scm_node() scm_node
#define apple_mtp_scm_start() scm_error
static int scm_node, scm_error;
#define dev_get_priv(d) (&state)
#define dev_get_uclass_priv(d) (&keyboard)
static int spi_marks;
#define bootstage_mark_name(id, name) record_mark(name)
static void record_mark(const char *name)
{
    if (!strcmp(name, "spikbd stdin"))
        spi_marks++;
    else {
        assert(!strcmp(name, "mtpkbd ready"));
        marks++;
    }
}
static int mtpkbd_bind_node(int node, struct udevice **out)
{
    *out = node == 1 ? &helper : &kbd;
    return 0;
}
static int device_probe(struct udevice *dev) { assert(dev == &kbd); return probe_error; }
static int mtpkbd_add_stdin(void) { return mux_error; }
static ulong get_timer(ulong start) { return checks - start; }
static void apple_mtp_kbd_check(int *input)
{
    assert(input == &keyboard.input);
    checks++;
    state.ready = respond;
}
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
''' + function(driver, 'static bool mtpkbd_is_stdin(') + function(
        driver, 'static int do_mtpkbd(') + r'''
static int run_command(const char *cmd, int flags)
{
    char *args[] = {"mtpkbd", "start"};
    assert(!strcmp(cmd, "mtpkbd start") && !flags);
    commands++;
    return do_mtpkbd(NULL, 0, 2, args);
}
''' + function(board, 'static bool apple_spi_keyboard_active(') + function(
        board, 'static void apple_typec_late_init(') + r'''
static void check(bool start, const char *initial, const char *expected, int ready)
{
    preboot = initial;
    checks = commands = marks = spi_marks = 0;
    state.ready = false;
    apple_typec_late_init(start);
    assert(spi_marks == (mux[0] == &spi || mux[1] == &spi));
    assert(commands == start && marks == ready);
    assert(expected ? preboot && !strcmp(preboot, expected) : !preboot);
}
int main(void)
{
    check(false, "usb start", "usb start", 0);
    mux[1] = &spi;
    check(false, "usb start", "", 0);
    check(false, "echo custom", "echo custom", 0);
    check(false, NULL, NULL, 0);
    mux[0] = &spi;
    mux[1] = &serial;
    check(false, "usb start", "", 0);
    mux[0] = &serial;
    mux[1] = &mtp;
    check(false, "usb start", "usb start", 0);
    check(true, "usb start", "usb start", 0);
    assert(checks == MTP_STARTUP_WAIT_MS);
    respond = true;
    check(true, "usb start", "", 1);
    check(true, "usb start; echo custom", "usb start; echo custom", 1);
    check(true, NULL, NULL, 1);
    check(true, "", "", 1);
    probe_error = -ENODEV;
    check(true, "usb start", "usb start", 0);
    assert(!checks);
    probe_error = 0;
    mux_error = -ENOMEM;
    check(true, "usb start", "usb start", 0);
    assert(checks == 1); /* Keep servicing discovery for Linux. */
    mux_error = 0;
    mux[1] = &serial;
    check(true, "usb start", "usb start", 0);
    mux[1] = &other;
    check(true, "usb start", "usb start", 0);
    /* The SCMMailbox keyboard waits for READY itself. */
    scm_node = 3;
    check(true, "usb start", "", 1);
    assert(!checks);
    scm_error = -ETIMEDOUT;
    check(true, "usb start", "usb start", 0);
}
'''
    c = tmp_path / 'preboot.c'
    binary = tmp_path / 'preboot'
    c.write_text(harness)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
                    '-Wno-unused-parameter', str(c), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
