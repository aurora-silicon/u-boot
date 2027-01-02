# SPDX-License-Identifier: GPL-2.0+
"""Host unit tests for Apple RTKit boot protocol validation."""
from pathlib import Path
import subprocess


def build_unit(repo: Path) -> str:
    rtkit = (repo / 'arch/arm/mach-apple/rtkit.c').read_text()
    body = '\n'.join(
        line for line in rtkit.splitlines() if not line.startswith('#include')
    )
    return r'''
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
typedef uint64_t u64;
typedef unsigned long ulong;

#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define BIT(n) (1ULL << (n))
#define GENMASK(h, l) (((~0ULL) - (1ULL << (l)) + 1ULL) & (~0ULL >> (63 - (h))))
#define GENMASK_ULL(h, l) GENMASK(h, l)
#define FIELD_GET(mask, reg) (((u64)(reg) & (u64)(mask)) >> __builtin_ctzll((u64)(mask)))
#define FIELD_PREP(mask, val) (((u64)(val) << __builtin_ctzll((u64)(mask))) & (u64)(mask))
#define ALIGN(v, a) (((v) + (a) - 1) & ~((a) - 1))
#define SZ_16K 0x4000
#define min_t(type, a, b) min((type)(a), (type)(b))
#define min(a, b) ((a) < (b) ? (a) : (b))
#ifndef ENOTSUPP
#define ENOTSUPP 524
#endif

#define APPLE_RTKIT_PWR_STATE_SLEEP	0x01
#define APPLE_RTKIT_PWR_STATE_QUIESCED	0x10
#define APPLE_RTKIT_PWR_STATE_ON	0x20
#define APPLE_RTKIT_PWR_STATE_INIT	0x220

struct apple_mbox_msg {
	u64 msg0;
	u32 msg1;
};

struct apple_rtkit_buffer {
	void *buffer;
	u64 dva;
	size_t size;
	bool is_mapped;
	int endpoint;
};

typedef int (*apple_rtkit_shmem_setup)(void *cookie,
				       struct apple_rtkit_buffer *buf);
typedef void (*apple_rtkit_shmem_destroy)(void *cookie,
					  struct apple_rtkit_buffer *buf);

struct udevice {
	const char *name;
};

struct mbox_chan {
	struct udevice *dev;
};

static struct apple_mbox_msg rx_queue[32];
static size_t rx_count, rx_pos;
static ulong now_us, rx_delay[ARRAY_SIZE(rx_queue)];

static ulong timer_get_us(void)
{
	return now_us;
}

static struct apple_mbox_msg tx_log[64];
static size_t tx_count;

static void reset_mbox(void)
{
	now_us = 0;
	memset(rx_delay, 0, sizeof(rx_delay));
	rx_count = 0;
	rx_pos = 0;
	tx_count = 0;
}

static void push_rx(u64 msg0, u32 msg1)
{
	assert(rx_count < ARRAY_SIZE(rx_queue));
	rx_queue[rx_count++] = (struct apple_mbox_msg){ msg0, msg1 };
}

static int mbox_send(struct mbox_chan *chan, const void *data)
{
	const struct apple_mbox_msg *msg = data;

	(void)chan;
	if (tx_count < ARRAY_SIZE(tx_log))
		tx_log[tx_count++] = *msg;
	return 0;
}

static int mbox_recv(struct mbox_chan *chan, void *data, ulong timeout)
{
	struct apple_mbox_msg *msg = data;

	(void)chan;
	if (rx_pos >= rx_count || rx_delay[rx_pos] > timeout) {
		now_us += timeout;
		if (rx_pos < rx_count)
			rx_delay[rx_pos] -= timeout;
		return -ETIMEDOUT;
	}
	now_us += rx_delay[rx_pos];
	*msg = rx_queue[rx_pos++];
	return 0;
}

static const char *machine_compat;

static bool of_machine_is_compatible(const char *compat)
{
	return machine_compat && !strcmp(machine_compat, compat);
}

static void *memalign(size_t alignment, size_t size)
{
	void *p = NULL;

	if (posix_memalign(&p, alignment, size))
		return NULL;
	return p;
}
struct apple_rtkit;
int apple_rtkit_set_ap_power(struct apple_rtkit *rtk, int pwrstate);
''' + body + r'''

static u64 mgmt_hello(u32 min_ver, u32 max_ver)
{
	return FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_HELLO) |
	       FIELD_PREP(APPLE_RTKIT_MGMT_HELLO_MINVER, min_ver) |
	       FIELD_PREP(APPLE_RTKIT_MGMT_HELLO_MAXVER, max_ver);
}

static u64 mgmt_epmap(u32 base, u32 bitmap, bool last)
{
	return FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_EPMAP) |
	       FIELD_PREP(APPLE_RTKIT_MGMT_EPMAP_BASE, base) |
	       FIELD_PREP(APPLE_RTKIT_MGMT_EPMAP_BITMAP, bitmap) |
	       (last ? APPLE_RTKIT_MGMT_EPMAP_LAST : 0);
}

static u64 mgmt_iop_ack(u32 state)
{
	return FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_SET_IOP_PWR_STATE_ACK) |
	       FIELD_PREP(APPLE_RTKIT_MGMT_PWR_STATE, state);
}

static void test_valid_boot(void)
{
	struct mbox_chan chan = { 0 };
	struct apple_rtkit *rtk = apple_rtkit_init(&chan, NULL, NULL, NULL);

	assert(rtk);
	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 0x13, false), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(1, 0x01, true), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_ON), APPLE_RTKIT_EP_MGMT);

	assert(apple_rtkit_boot(rtk) == 0);
	/* INIT + HELLO_REPLY + 2 EPMAP_REPLY + 3 STARTEP (eps 1, 4, 32) */
	assert(tx_count == 7);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_TYPE, tx_log[1].msg0) == APPLE_RTKIT_MGMT_HELLO_REPLY);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_HELLO_MINVER, tx_log[1].msg0) == 12);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_HELLO_MAXVER, tx_log[1].msg0) == 12);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[4].msg0) == 1);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[5].msg0) == 4);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[6].msg0) == 32);

	apple_rtkit_free(rtk);
}

static void test_epmap_overflow_and_duplicate_base(void)
{
	struct mbox_chan chan = { 0 };
	struct apple_rtkit *rtk = apple_rtkit_init(&chan, NULL, NULL, NULL);

	assert(rtk);

	/* >8 full EPMAP chunks (>256 endpoints) must not overflow endpoints[256]. */
	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	for (u32 b = 0; b < 8; b++)
		push_rx(mgmt_epmap(b, 0xffffffffU, false), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 0xffffffffU, true), APPLE_RTKIT_EP_MGMT);
	assert(apple_rtkit_boot(rtk) == -EPROTO);

	/* Duplicate base chunk must be rejected cleanly with -EPROTO. */
	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 0x03, false), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 0x03, true), APPLE_RTKIT_EP_MGMT);
	assert(apple_rtkit_boot(rtk) == -EPROTO);

	apple_rtkit_free(rtk);
}

static void test_inverted_hello_version_range(void)
{
	struct mbox_chan chan = { 0 };
	struct apple_rtkit *rtk = apple_rtkit_init(&chan, NULL, NULL, NULL);

	assert(rtk);
	reset_mbox();
	push_rx(mgmt_hello(12, 11), APPLE_RTKIT_EP_MGMT);
	assert(apple_rtkit_boot(rtk) == -EINVAL);
	/* Only the initial SET_IOP_PWR_STATE(INIT) was sent; no HELLO_REPLY. */
	assert(tx_count == 1);

	apple_rtkit_free(rtk);
}

static void test_t6050_sys_ep_mask(void)
{
	struct udevice dev = { .name = "mailbox" };
	struct mbox_chan chan = { .dev = &dev };
	struct apple_rtkit *rtk = apple_rtkit_init(&chan, NULL, NULL, NULL);

	assert(rtk);
	machine_compat = "apple,t6050";

	/* Full mask starts debug, crashlog, syslog, ioreport, oslog in order. */
	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 0x51f, true), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_ON), APPLE_RTKIT_EP_MGMT);
	assert(apple_rtkit_boot(rtk) == 0);
	/* INIT + HELLO_REPLY + EPMAP_REPLY + 5 STARTEP + SET_AP_PWR_STATE(ON) */
	assert(tx_count == 9);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[3].msg0) == APPLE_RTKIT_EP_DEBUG);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[4].msg0) == APPLE_RTKIT_EP_CRASHLOG);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[5].msg0) == APPLE_RTKIT_EP_SYSLOG);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[6].msg0) == APPLE_RTKIT_EP_IOREPORT);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[7].msg0) == APPLE_RTKIT_EP_OSLOG);

	/* Retained MTP mask suppresses debug, syslog, and tracekit. */
	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 0x51f, true), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_ON), APPLE_RTKIT_EP_MGMT);
	assert(apple_rtkit_boot_retained_mtp(rtk) == 0);
	/* INIT + HELLO_REPLY + EPMAP_REPLY + 3 STARTEP + SET_AP_PWR_STATE(ON) */
	assert(tx_count == 7);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[3].msg0) == APPLE_RTKIT_EP_CRASHLOG);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[4].msg0) == APPLE_RTKIT_EP_IOREPORT);
	assert(FIELD_GET(APPLE_RTKIT_MGMT_STARTEP_EP, tx_log[5].msg0) == APPLE_RTKIT_EP_OSLOG);

	machine_compat = NULL;
	apple_rtkit_free(rtk);
}

static void test_boot_ap_deadline(void)
{
	struct udevice dev = { .name = "mailbox" };
	struct mbox_chan chan = { .dev = &dev };
	struct apple_rtkit *rtk = apple_rtkit_init(&chan, NULL, NULL, NULL);
	u64 ap = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_SET_AP_PWR_STATE);

	assert(rtk);
	machine_compat = "apple,t8152";
	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 1, true), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_ON), APPLE_RTKIT_EP_MGMT);
	/* Four debug messages must not cut short the AP wait. */
	for (int i = 0; i < 4; i++)
		push_rx(0, APPLE_RTKIT_EP_DEBUG);
	push_rx(ap | APPLE_RTKIT_PWR_STATE_ON, APPLE_RTKIT_EP_MGMT);
	rx_delay[rx_count - 1] = 150000;
	assert(!apple_rtkit_boot(rtk));
	assert(rx_pos == rx_count && now_us == 150000);

	/* Traffic must not extend the budget. A silent AP still needs quiescing. */
	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 1, true), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_ON), APPLE_RTKIT_EP_MGMT);
	push_rx(0, APPLE_RTKIT_EP_DEBUG);
	rx_delay[rx_count - 1] = 30000;
	assert(!apple_rtkit_boot(rtk));
	assert(now_us == 200000);
	reset_mbox();
	push_rx(ap | APPLE_RTKIT_PWR_STATE_QUIESCED, APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_SLEEP), APPLE_RTKIT_EP_MGMT);
	assert(!apple_rtkit_shutdown(rtk, APPLE_RTKIT_PWR_STATE_SLEEP));
	assert(tx_count == 2 && tx_log[0].msg0 == (ap | APPLE_RTKIT_PWR_STATE_QUIESCED));

	/* Protocol errors still fail boot. */
	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 1, true), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_ON), APPLE_RTKIT_EP_MGMT);
	push_rx(0, 32);
	assert(apple_rtkit_boot(rtk) == -EINVAL);

	machine_compat = NULL;
	apple_rtkit_free(rtk);
}

static void test_retained_power_order(void)
{
	struct mbox_chan chan = { 0 };
	struct apple_rtkit *rtk = apple_rtkit_init(&chan, NULL, NULL, NULL);
	u64 ap = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_SET_AP_PWR_STATE) |
		 FIELD_PREP(APPLE_RTKIT_MGMT_PWR_STATE, APPLE_RTKIT_PWR_STATE_ON);

	reset_mbox();
	assert(apple_rtkit_boot_retained_mtp(rtk) == -ETIMEDOUT);
	assert(tx_count == 1); /* No AP request before endpoint negotiation. */

	reset_mbox();
	push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_epmap(0, 1, true), APPLE_RTKIT_EP_MGMT);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_ON), APPLE_RTKIT_EP_MGMT);
	assert(!apple_rtkit_boot_retained_mtp(rtk));
	assert(tx_count == 3 && !now_us);

	for (int ack = 0; ack <= 2; ack++) {
		reset_mbox();
		push_rx(mgmt_hello(11, 12), APPLE_RTKIT_EP_MGMT);
		push_rx(mgmt_epmap(0, 1, true), APPLE_RTKIT_EP_MGMT);
		if (ack)
			push_rx(ap, APPLE_RTKIT_EP_MGMT);
		if (ack == 2)
			push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_ON), APPLE_RTKIT_EP_MGMT);
		rx_delay[2] = TIMEOUT_1SEC_US + 1;
		assert(apple_rtkit_boot_retained_mtp(rtk) == (ack == 2 ? 0 : -ETIMEDOUT));
		assert(tx_count == 4 && tx_log[3].msg0 == ap);
	}
	assert(!apple_rtkit_set_ap_power(rtk, APPLE_RTKIT_PWR_STATE_ON));
	assert(tx_count == 4);
	apple_rtkit_free(rtk);
}

static void test_sleep_deadline(void)
{
	struct mbox_chan chan = { 0 };
	struct apple_rtkit *rtk = apple_rtkit_init(&chan, NULL, NULL, NULL);

	assert(rtk);
	rtk->ap_pwr = APPLE_RTKIT_PWR_STATE_QUIESCED;
	rtk->iop_pwr = APPLE_RTKIT_PWR_STATE_ON;
	reset_mbox();
	/* A quiet context save exceeds one second, within the sleep budget. */
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_SLEEP), APPLE_RTKIT_EP_MGMT);
	rx_delay[0] = 1500000;
	assert(apple_rtkit_shutdown(rtk, APPLE_RTKIT_PWR_STATE_SLEEP) == 0);
	assert(now_us == 1500000 && tx_count == 1);

	/* Unrelated messages must not extend the overall deadline. */
	rtk->iop_pwr = APPLE_RTKIT_PWR_STATE_ON;
	reset_mbox();
	push_rx(0, APPLE_RTKIT_EP_DEBUG);
	push_rx(mgmt_iop_ack(APPLE_RTKIT_PWR_STATE_SLEEP), APPLE_RTKIT_EP_MGMT);
	rx_delay[0] = 750000;
	rx_delay[1] = APPLE_RTKIT_PWR_TIMEOUT_US;
	assert(apple_rtkit_shutdown(rtk, APPLE_RTKIT_PWR_STATE_SLEEP) == -ETIMEDOUT);
	assert(now_us == APPLE_RTKIT_PWR_TIMEOUT_US && rx_pos == 1);
	assert(rtk->iop_pwr == APPLE_RTKIT_PWR_STATE_ON);

	/* The existing idle timeout for other transitions is unchanged. */
	reset_mbox();
	assert(apple_rtkit_shutdown(rtk, APPLE_RTKIT_PWR_STATE_QUIESCED) == -ETIMEDOUT);
	assert(now_us == TIMEOUT_1SEC_US);
	apple_rtkit_free(rtk);
}

static void test_free_null(void)
{
	apple_rtkit_free(NULL);
}

int main(void)
{
	test_valid_boot();
	test_retained_power_order();
	test_epmap_overflow_and_duplicate_base();
	test_inverted_hello_version_range();
	test_t6050_sys_ep_mask();
	test_boot_ap_deadline();
	test_sleep_deadline();
	test_free_null();
	printf("PASS\n");
	return 0;
}
'''


def test_apple_rtkit_protocol_validation(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    source = tmp_path / 'test_apple_rtkit.c'
    binary = tmp_path / 'test_apple_rtkit'
    source.write_text(build_unit(repo))
    subprocess.run(
        ['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
         '-Wno-unused-parameter', '-Wno-sign-compare',
         '-Wno-calloc-transposed-args', str(source), '-o', str(binary)],
        check=True,
    )
    subprocess.run([str(binary)], check=True)
