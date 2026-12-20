# SPDX-License-Identifier: GPL-2.0+
"""Exercise USB keyboard probe failure, OOM, and remove cleanup paths under ASan/UBSan."""

from pathlib import Path
import subprocess
import pytest


def extract_function(source, signature):
    start = source.index(signature)
    return source[start:source.index('\n}\n', start) + 3]


@pytest.fixture(scope='module')
def harness_binary(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('usb_kbd_lifecycle')
    src_path = Path(__file__).resolve().parents[3] / 'common' / 'usb_kbd.c'
    source = src_path.read_text()

    probe_dev = extract_function(source, 'static int usb_kbd_probe_dev(')
    probe_kbd = extract_function(source, 'static int probe_usb_keyboard(')
    probe_dm = extract_function(source, 'static int usb_kbd_probe(')
    remove_dm = extract_function(source, 'static int usb_kbd_remove(')

    unit = tmp_path / 'usb_kbd_lifecycle.c'
    unit.write_text(r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;

#define CONFIG_IS_ENABLED(x) 1
#define DEVNAME "usbkbd"
#define DEV_FLAGS_INPUT 0x00000001
#define DEV_FLAGS_DM 0x00000004
#define BOOTSTAGE_ID_USB_KBD 0
#define USB_DMA_MINALIGN 64
#define USB_KBD_BOOT_REPORT_SIZE 8
#define USB_KBD_BUFFER_LEN 0x20
#define USB_KBD_MAX_DEVS 8
#define USB_MAX_ACTIVE_INTERFACES 4
#define USB_CLASS_HID 3
#define USB_SUB_HID_BOOT 1
#define USB_PROT_HID_KEYBOARD 1
#define USB_VENDOR_ID_APPLE 0x05ac
#define USB_VENDOR_ID_KEYCHRON 0x3434
#define USB_HID_QUIRK_POLL_NO_REPORT_IDLE (1U << 0)
#define REPEAT_RATE 40
#undef stdin
#define stdin 0

#define debug(...) ((void)0)
#define min(a, b) ((a) < (b) ? (a) : (b))
#define roundup(x, y) ((((x) + ((y) - 1)) / (y)) * (y))

struct int_queue {
	int dummy;
};

struct usb_endpoint_descriptor {
	u8 bmAttributes;
	u8 bEndpointAddress;
	u8 bInterval;
};

struct usb_interface_descriptor {
	u8 bInterfaceNumber;
	u8 bInterfaceClass;
	u8 bInterfaceSubClass;
	u8 bInterfaceProtocol;
	u8 bNumEndpoints;
};

struct usb_interface {
	struct usb_interface_descriptor desc;
	struct usb_endpoint_descriptor ep_desc[4];
};

struct usb_config {
	u8 no_of_if;
	struct usb_interface if_desc[USB_MAX_ACTIVE_INTERFACES];
};

struct usb_device_descriptor {
	u8 bNumConfigurations;
	u16 idVendor;
	u16 idProduct;
};

struct usb_device {
	struct usb_device_descriptor descriptor;
	struct usb_config config;
	void *privptr;
	int (*irq_handle)(struct usb_device *dev);
};

struct udevice {
	struct usb_device *parent_priv;
};

struct stdio_dev {
	char name[32];
	int flags;
	int (*getc)(struct stdio_dev *sdev);
	int (*tstc)(struct stdio_dev *sdev);
	void *priv;
};

struct usb_kbd_pdata {
	unsigned long intpipe;
	int intpktsize;
	int intinterval;
	unsigned long last_report;
	struct int_queue *intq;
	uint32_t ifnum;
	uint32_t repeat_delay;
	uint32_t usb_in_pointer;
	uint32_t usb_out_pointer;
	uint8_t usb_kbd_buffer[USB_KBD_BUFFER_LEN];
	uint8_t *new;
	uint8_t old[USB_KBD_BOOT_REPORT_SIZE];
	uint8_t flags;
};

static struct usb_device *usb_kbd_devs[USB_KBD_MAX_DEVS];
static int usb_kbd_count;

static bool fail_memalign;
static int fake_usb_int_msg_ret;
static int fake_stdio_register_ret;
static bool stdio_registered;
static struct stdio_dev registered_sdev;
static int iomux_replace_calls;

static void *memalign(size_t alignment, size_t size)
{
	void *ptr = NULL;

	if (fail_memalign)
		return NULL;
	if (posix_memalign(&ptr, alignment, size) != 0)
		return NULL;
	return ptr;
}

static struct usb_device *dev_get_parent_priv(struct udevice *dev)
{
	return dev->parent_priv;
}

static int usb_kbd_irq(struct usb_device *dev)
{
	struct usb_kbd_pdata *data = dev->privptr;

	return data->new[0];
}

static int usb_kbd_getc(struct stdio_dev *sdev)
{
	(void)sdev;
	return 0;
}

static int usb_kbd_testc(struct stdio_dev *sdev)
{
	(void)sdev;
	return 0;
}

static unsigned long usb_rcvintpipe(struct usb_device *dev, u8 ep)
{
	(void)dev;
	return ep;
}

static int usb_maxpacket(struct usb_device *dev, unsigned long pipe)
{
	(void)dev;
	(void)pipe;
	return USB_KBD_BOOT_REPORT_SIZE;
}

static int usb_set_protocol(struct usb_device *dev, int ifnum, int protocol)
{
	(void)dev;
	(void)ifnum;
	(void)protocol;
	return 0;
}

static int usb_set_idle(struct usb_device *dev, int ifnum, int duration, int report_id)
{
	(void)dev;
	(void)ifnum;
	(void)duration;
	(void)report_id;
	return 0;
}

static int usb_int_msg(struct usb_device *dev, unsigned long pipe, void *buffer,
		       int transfer_len, int interval, bool nonblock)
{
	(void)dev;
	(void)pipe;
	(void)transfer_len;
	(void)interval;
	(void)nonblock;
	assert(buffer != NULL);
	return fake_usb_int_msg_ret;
}

static int stdio_register(struct stdio_dev *dev)
{
	if (fake_stdio_register_ret)
		return fake_stdio_register_ret;
	registered_sdev = *dev;
	stdio_registered = true;
	return 0;
}

static struct stdio_dev *stdio_get_by_name(const char *name)
{
	if (stdio_registered && !strcmp(name, registered_sdev.name))
		return &registered_sdev;
	return NULL;
}

static int stdio_deregister_dev(struct stdio_dev *dev, int force)
{
	(void)dev;
	(void)force;
	stdio_registered = false;
	memset(&registered_sdev, 0, sizeof(registered_sdev));
	return 0;
}

static char *env_get(const char *name)
{
	(void)name;
	return NULL;
}

static int iomux_doenv(const int console, const char *arg)
{
	(void)console;
	(void)arg;
	return 0;
}

static int iomux_replace_device(const int console, const char *old, const char *new)
{
	(void)console;
	(void)old;
	(void)new;
	iomux_replace_calls++;
	return 0;
}

static void bootstage_mark_name(int id, const char *name)
{
	(void)id;
	(void)name;
}

static void init_kbd_udev(struct usb_device *udev, u16 vid, u16 pid)
{
	memset(udev, 0, sizeof(*udev));
	udev->descriptor.bNumConfigurations = 1;
	udev->descriptor.idVendor = vid;
	udev->descriptor.idProduct = pid;
	udev->config.no_of_if = 1;
	udev->config.if_desc[0].desc.bInterfaceNumber = 0;
	udev->config.if_desc[0].desc.bInterfaceClass = USB_CLASS_HID;
	udev->config.if_desc[0].desc.bInterfaceSubClass = USB_SUB_HID_BOOT;
	udev->config.if_desc[0].desc.bInterfaceProtocol = USB_PROT_HID_KEYBOARD;
	udev->config.if_desc[0].desc.bNumEndpoints = 1;
	udev->config.if_desc[0].ep_desc[0].bmAttributes = 3;
	udev->config.if_desc[0].ep_desc[0].bEndpointAddress = 0x81;
	udev->config.if_desc[0].ep_desc[0].bInterval = 10;
}
""" + probe_dev + probe_kbd + probe_dm + remove_dm + r"""

int main(int argc, char **argv)
{
	assert(argc == 2);

	if (!strcmp(argv[1], "memalign_oom")) {
		struct usb_device udev;

		init_kbd_udev(&udev, USB_VENDOR_ID_APPLE, 0x029a);
		fail_memalign = true;
		assert(usb_kbd_probe_dev(&udev, 0) == 0);
		assert(udev.privptr == NULL);
		assert(udev.irq_handle == NULL);
		return 0;
	}

	if (!strcmp(argv[1], "probe_fail_no_leak")) {
		struct usb_device udev;

		init_kbd_udev(&udev, 0x046d, 0xc31c);
		fake_usb_int_msg_ret = -EIO;
		assert(usb_kbd_probe_dev(&udev, 0) == 0);
		return 0;
	}

	if (!strcmp(argv[1], "probe_fail_cleanup")) {
		struct usb_device udev;

		init_kbd_udev(&udev, 0x046d, 0xc31c);
		fake_usb_int_msg_ret = -EIO;
		assert(usb_kbd_probe_dev(&udev, 0) == 0);
		assert(udev.privptr == NULL);
		assert(udev.irq_handle == NULL);
		return 0;
	}

	if (!strcmp(argv[1], "stdio_register_fail")) {
		struct usb_device udev;
		struct udevice dm = { .parent_priv = &udev };

		init_kbd_udev(&udev, USB_VENDOR_ID_APPLE, 0x029a);
		fake_stdio_register_ret = -ENOMEM;
		assert(usb_kbd_probe(&dm) == -ENOMEM);
		assert(udev.privptr == NULL);
		assert(udev.irq_handle == NULL);
		assert(usb_kbd_count == 0);
		assert(usb_kbd_devs[0] == NULL);
		return 0;
	}

	if (!strcmp(argv[1], "multi_remove_cleanup")) {
		struct usb_device udev0, udev1;
		struct udevice dm0 = { .parent_priv = &udev0 };
		struct udevice dm1 = { .parent_priv = &udev1 };

		init_kbd_udev(&udev0, USB_VENDOR_ID_APPLE, 0x029a);
		init_kbd_udev(&udev1, 0x046d, 0xc31c);
		assert(usb_kbd_probe(&dm0) == 0);
		assert(usb_kbd_probe(&dm1) == 0);
		assert(usb_kbd_count == 2);
		assert(stdio_get_by_name(DEVNAME)->priv == &udev0);

		assert(usb_kbd_remove(&dm0) == 0);
		assert(udev0.privptr == NULL);
		assert(udev0.irq_handle == NULL);
		assert(usb_kbd_count == 1);
		assert(usb_kbd_devs[0] == &udev1);
		assert(usb_kbd_devs[1] == NULL);
		assert(stdio_get_by_name(DEVNAME)->priv == &udev1);

		assert(usb_kbd_remove(&dm1) == 0);
		assert(udev1.privptr == NULL);
		assert(udev1.irq_handle == NULL);
		assert(usb_kbd_count == 0);
		assert(usb_kbd_devs[0] == NULL);
		assert(stdio_get_by_name(DEVNAME) == NULL);
		assert(iomux_replace_calls == 1);
		return 0;
	}

	return 2;
}
""")

    binary = tmp_path / 'usb_kbd_lifecycle'
    subprocess.run([
        'cc', '-std=gnu11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
        '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
        '-fno-sanitize-recover=undefined',
        str(unit), '-o', str(binary),
    ], check=True)
    return binary


@pytest.mark.parametrize('case', [
    'memalign_oom',
    'probe_fail_no_leak',
    'probe_fail_cleanup',
    'stdio_register_fail',
    'multi_remove_cleanup',
])
def test_usb_kbd_lifecycle(harness_binary, case):
    res = subprocess.run([str(harness_binary), case],
                         capture_output=True, text=True)
    assert res.returncode == 0, f"{case} failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
