// SPDX-License-Identifier: GPL-2.0+
/*
 * (C) Copyright 2021 Mark Kettenis <kettenis@openbsd.org>
 * (C) Copyright 2021 Copyright The Asahi Linux Contributors
 */

#include <dm/device.h>
#include <mailbox.h>
#include <malloc.h>
#include <time.h>

#include <asm/arch/rtkit.h>
#include <linux/apple-mailbox.h>
#include <linux/bug.h>
#include <linux/bitfield.h>
#include <linux/bitops.h>
#include <linux/errno.h>
#include <linux/sizes.h>
#include <linux/types.h>

#define APPLE_RTKIT_EP_MGMT 0
#define APPLE_RTKIT_EP_CRASHLOG	1
#define APPLE_RTKIT_EP_SYSLOG 2
#define APPLE_RTKIT_EP_DEBUG 3
#define APPLE_RTKIT_EP_IOREPORT 4
#define APPLE_RTKIT_EP_OSLOG 8
#define APPLE_RTKIT_EP_TRACEKIT 10

/* Messages for management endpoint. */
#define APPLE_RTKIT_MGMT_TYPE GENMASK(59, 52)

#define APPLE_RTKIT_MGMT_PWR_STATE GENMASK(15, 0)

#define APPLE_RTKIT_MGMT_HELLO 1
#define APPLE_RTKIT_MGMT_HELLO_REPLY 2
#define APPLE_RTKIT_MGMT_HELLO_MINVER GENMASK(15, 0)
#define APPLE_RTKIT_MGMT_HELLO_MAXVER GENMASK(31, 16)

#define APPLE_RTKIT_MGMT_STARTEP 5
#define APPLE_RTKIT_MGMT_STARTEP_EP GENMASK(39, 32)
#define APPLE_RTKIT_MGMT_STARTEP_FLAG BIT(1)

#define APPLE_RTKIT_MGMT_SET_IOP_PWR_STATE 6
#define APPLE_RTKIT_MGMT_SET_IOP_PWR_STATE_ACK 7
#define APPLE_RTKIT_MGMT_SET_AP_PWR_STATE 11

#define APPLE_RTKIT_MGMT_EPMAP 8
#define APPLE_RTKIT_MGMT_EPMAP_LAST BIT(51)
#define APPLE_RTKIT_MGMT_EPMAP_BASE GENMASK(34, 32)
#define APPLE_RTKIT_MGMT_EPMAP_BITMAP GENMASK(31, 0)

#define APPLE_RTKIT_MGMT_EPMAP_REPLY 8
#define APPLE_RTKIT_MGMT_EPMAP_REPLY_MORE BIT(0)

#define APPLE_RTKIT_OSLOG_TYPE GENMASK_ULL(63, 56)
#define APPLE_RTKIT_OSLOG_BUFFER_REQUEST 1
#define APPLE_RTKIT_OSLOG_LOG 2
#define APPLE_RTKIT_OSLOG_SIZE GENMASK_ULL(55, 36)
#define APPLE_RTKIT_OSLOG_IOVA GENMASK_ULL(35, 0)

#define APPLE_RTKIT_MIN_SUPPORTED_VERSION 11
#define APPLE_RTKIT_MAX_SUPPORTED_VERSION 12

/* Messages for internal endpoints. */
#define APPLE_RTKIT_BUFFER_REQUEST 1
#define APPLE_RTKIT_BUFFER_REQUEST_SIZE GENMASK(51, 44)
#define APPLE_RTKIT_BUFFER_REQUEST_IOVA GENMASK(43, 0)

#define TIMEOUT_1SEC_US 1000000
#define APPLE_RTKIT_PWR_TIMEOUT_US (5 * TIMEOUT_1SEC_US)

struct apple_rtkit {
	struct mbox_chan *chan;
	void *cookie;
	apple_rtkit_shmem_setup shmem_setup;
	apple_rtkit_shmem_destroy shmem_destroy;

	struct apple_rtkit_buffer syslog_buffer;
	struct apple_rtkit_buffer crashlog_buffer;
	struct apple_rtkit_buffer ioreport_buffer;
	struct apple_rtkit_buffer oslog_buffer;

	int iop_pwr;
	int ap_pwr;

	/* The one application endpoint this client uses, see apple_rtkit_set_app(). */
	int app_ep;
	apple_rtkit_app_rx app_rx;
};

struct apple_rtkit *apple_rtkit_init(struct mbox_chan *chan, void *cookie,
				     apple_rtkit_shmem_setup shmem_setup,
				     apple_rtkit_shmem_destroy shmem_destroy)
{
	struct apple_rtkit *rtk;

	rtk = calloc(sizeof(*rtk), 1);
	if (!rtk)
		return NULL;

	rtk->chan = chan;
	rtk->cookie = cookie;
	rtk->shmem_setup = shmem_setup;
	rtk->shmem_destroy = shmem_destroy;

	return rtk;
}

/* Snapshot protocol descriptors before the next stage starts receiving. */
int apple_rtkit_get_buffers(struct apple_rtkit *rtk,
			   struct apple_rtkit_buffer *buffers, size_t count)
{
	const struct apple_rtkit_buffer *live[] = {
		&rtk->crashlog_buffer, &rtk->syslog_buffer,
		&rtk->ioreport_buffer, &rtk->oslog_buffer,
	};
	int n = 0;

	for (int i = 0; i < ARRAY_SIZE(live); i++) {
		if (!live[i]->size)
			continue;
		if (n >= count)
			return -ENOSPC;
		buffers[n++] = *live[i];
	}
	return n;
}

void apple_rtkit_free(struct apple_rtkit *rtk)
{
	if (!rtk)
		return;
	if (rtk->shmem_destroy) {
		if (rtk->syslog_buffer.buffer)
			rtk->shmem_destroy(rtk->cookie, &rtk->syslog_buffer);
		if (rtk->crashlog_buffer.buffer)
			rtk->shmem_destroy(rtk->cookie, &rtk->crashlog_buffer);
		if (rtk->ioreport_buffer.buffer)
			rtk->shmem_destroy(rtk->cookie, &rtk->ioreport_buffer);
		if (rtk->oslog_buffer.buffer)
			rtk->shmem_destroy(rtk->cookie, &rtk->oslog_buffer);
	} else {
		if (rtk->syslog_buffer.buffer)
			free(rtk->syslog_buffer.buffer);
		if (rtk->crashlog_buffer.buffer)
			free(rtk->crashlog_buffer.buffer);
		if (rtk->ioreport_buffer.buffer)
			free(rtk->ioreport_buffer.buffer);
		if (rtk->oslog_buffer.buffer)
			free(rtk->oslog_buffer.buffer);
	}
	free(rtk);
}

static int rtkit_handle_buf_req(struct apple_rtkit *rtk, int endpoint, struct apple_mbox_msg *msg)
{
	struct apple_rtkit_buffer *buf;
	struct apple_rtkit_buffer request = { 0 };
	int ret;

	switch (endpoint) {
	case APPLE_RTKIT_EP_CRASHLOG:
		buf = &rtk->crashlog_buffer;
		break;
	case APPLE_RTKIT_EP_SYSLOG:
		buf = &rtk->syslog_buffer;
		break;
	case APPLE_RTKIT_EP_IOREPORT:
		buf = &rtk->ioreport_buffer;
		break;
	case APPLE_RTKIT_EP_OSLOG:
		buf = &rtk->oslog_buffer;
		break;
	default:
		printf("%s: unexpected endpoint %d\n", __func__, endpoint);
		return -1;
	}

	switch (endpoint) {
	case APPLE_RTKIT_EP_OSLOG:
		request.size = FIELD_GET(APPLE_RTKIT_OSLOG_SIZE, msg->msg0);
		request.dva = FIELD_GET(APPLE_RTKIT_OSLOG_IOVA, msg->msg0) << 12;
		break;
	default:
		request.size = FIELD_GET(APPLE_RTKIT_BUFFER_REQUEST_SIZE,
					 msg->msg0) << 12;
		request.dva = FIELD_GET(APPLE_RTKIT_BUFFER_REQUEST_IOVA,
					msg->msg0);
		break;
	}
	request.is_mapped = !!request.dva;
	request.endpoint = endpoint;

	if (!request.size) {
		printf("%s: unexpected request for buffer without size\n", __func__);
		return -EINVAL;
	}
	/* Linux retains live buffers across duplicate requests. */
	if (buf->size) {
		if (request.size != buf->size ||
		    (request.dva != buf->dva &&
		     (request.dva || buf->is_mapped)))
			return -EBUSY;
		goto reply;
	}
	if (request.is_mapped && !rtk->shmem_setup)
		return -EINVAL;

	if (rtk->shmem_setup) {
		ret = rtk->shmem_setup(rtk->cookie, &request);
		if (ret < 0) {
			printf("%s: shmem_setup failed for endpoint %d (%d)\n",
			       __func__, endpoint, ret);
			return ret;
		}
	} else {
		request.buffer = memalign(SZ_16K, ALIGN(request.size, SZ_16K));
		if (!request.buffer)
			return -ENOMEM;
		request.dva = (u64)request.buffer;
	}
	*buf = request;

reply:
	if (!buf->is_mapped) {
		/* oslog uses different fields */
		if (endpoint == APPLE_RTKIT_EP_OSLOG) {
			msg->msg0 = FIELD_PREP(APPLE_RTKIT_OSLOG_TYPE,
					       APPLE_RTKIT_OSLOG_BUFFER_REQUEST);
			msg->msg0 |= FIELD_PREP(APPLE_RTKIT_OSLOG_SIZE, buf->size);
			msg->msg0 |= FIELD_PREP(APPLE_RTKIT_OSLOG_IOVA, buf->dva >> 12);
		} else {
			msg->msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE,
					   APPLE_RTKIT_BUFFER_REQUEST);
			msg->msg0 |= FIELD_PREP(APPLE_RTKIT_BUFFER_REQUEST_SIZE, buf->size >> 12);
			msg->msg0 |= FIELD_PREP(APPLE_RTKIT_BUFFER_REQUEST_IOVA, buf->dva);
		}

		ret = mbox_send(rtk->chan, msg);
		return ret;
	}

	return 0;
}

int apple_rtkit_poll(struct apple_rtkit *rtk, ulong timeout)
{
	struct apple_mbox_msg msg;
	int ret;
	int endpoint;
	int msgtype;

	ret = mbox_recv(rtk->chan, &msg, timeout);
	if (ret < 0)
		return ret;

	endpoint = msg.msg1;
	msgtype = FIELD_GET(APPLE_RTKIT_MGMT_TYPE, msg.msg0);

	if (endpoint == APPLE_RTKIT_EP_CRASHLOG ||
		endpoint == APPLE_RTKIT_EP_SYSLOG ||
		endpoint == APPLE_RTKIT_EP_IOREPORT) {
		if (msgtype == APPLE_RTKIT_BUFFER_REQUEST) {
			ret = rtkit_handle_buf_req(rtk, endpoint, &msg);
			if (ret < 0)
				return ret;
			return 0;
		}
	}

	if (endpoint == APPLE_RTKIT_EP_OSLOG) {
		msgtype = FIELD_GET(APPLE_RTKIT_OSLOG_TYPE, msg.msg0);

		if (msgtype == APPLE_RTKIT_OSLOG_BUFFER_REQUEST) {
			ret = rtkit_handle_buf_req(rtk, endpoint, &msg);
			if (ret < 0)
				return ret;
			return 0;
		} else if (msgtype == APPLE_RTKIT_OSLOG_LOG && rtk->app_rx) {
			/*
			 * Firmware holds its next counter, and later refuses an
			 * AP power notice, until this one is echoed. The OS that
			 * takes the session over would inherit that debt.
			 */
			return mbox_send(rtk->chan, &msg);
		} else {
			/* Ignore */
			return 0;
		}
	}

	if (endpoint == APPLE_RTKIT_EP_IOREPORT) {
		// these two messages have to be ack-ed for proper startup
		if (msgtype == 0xc || msgtype == 0x8) {
			ret = mbox_send(rtk->chan, &msg);
			if (ret < 0)
				return ret;
			return 0;
		}
	}

	if (endpoint == APPLE_RTKIT_EP_SYSLOG) {
		/* Ignore init */
		if (msgtype == 0x8)
			return 0;

		/* Ack logs */
		if (msgtype == 0x5) {
			ret = mbox_send(rtk->chan, &msg);
			if (ret < 0)
				return ret;
			return 0;
		}
	}
	if (endpoint == APPLE_RTKIT_EP_DEBUG ||
	    endpoint == APPLE_RTKIT_EP_TRACEKIT)
		return 0;

	if (rtk->app_rx && endpoint == rtk->app_ep) {
		rtk->app_rx(rtk->cookie, msg.msg0);
		return 0;
	}

	if (endpoint != APPLE_RTKIT_EP_MGMT) {
		printf("%s: unexpected endpoint %d\n", __func__, endpoint);
		return -EINVAL;
	}

	switch (msgtype) {
		case APPLE_RTKIT_MGMT_SET_IOP_PWR_STATE_ACK:
			rtk->iop_pwr = FIELD_GET(APPLE_RTKIT_MGMT_PWR_STATE, msg.msg0);
			return 0;
		case APPLE_RTKIT_MGMT_SET_AP_PWR_STATE:
			rtk->ap_pwr = FIELD_GET(APPLE_RTKIT_MGMT_PWR_STATE, msg.msg0);
			return 0;
		default:
			printf("%s: unexpected message type %d\n", __func__, msgtype);

			/* Just ignore it */
			return 0;
	}
}

static int apple_rtkit_wait_pwr(struct apple_rtkit *rtk, const int *state,
				int target, ulong timeout_us)
{
	ulong start = timer_get_us();

	while (*state != target) {
		ulong elapsed = timer_get_us() - start;
		ulong remaining;
		int ret;

		if (elapsed >= timeout_us)
			return -ETIMEDOUT;
		remaining = timeout_us - elapsed;
		/* ANS may be silent while saving its context before sleep. */
		if (target != APPLE_RTKIT_PWR_STATE_SLEEP)
			remaining = min_t(ulong, remaining, TIMEOUT_1SEC_US);
		ret = apple_rtkit_poll(rtk, remaining);
		if (ret < 0)
			return ret;
	}

	return 0;
}

/*
 * T6050: start the system endpoints the way m1n1 and Linux do there: debug,
 * crashlog, syslog, ioreport, oslog in that order, and nothing else.  Wait
 * for the IOP to reach ON, then send AP power ON and give its acknowledgment
 * a short window; not every coprocessor sends it.
 */
static int apple_rtkit_boot_t6050(struct apple_rtkit *rtk, const int *endpoints,
				  int nendpoints, u32 system_eps)
{
	static const u8 order[] = {
		APPLE_RTKIT_EP_DEBUG, APPLE_RTKIT_EP_CRASHLOG, APPLE_RTKIT_EP_SYSLOG,
		APPLE_RTKIT_EP_IOREPORT, APPLE_RTKIT_EP_OSLOG,
	};
	struct apple_mbox_msg msg;
	int i, j, ret;

	for (i = 0; i < ARRAY_SIZE(order); i++) {
		if (!(system_eps & BIT(order[i])))
			continue;
		for (j = 0; j < nendpoints && endpoints[j] != order[i]; j++)
			;
		if (j == nendpoints)
			continue;

		msg.msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_STARTEP) |
			FIELD_PREP(APPLE_RTKIT_MGMT_STARTEP_EP, order[i]) |
			APPLE_RTKIT_MGMT_STARTEP_FLAG;
		msg.msg1 = APPLE_RTKIT_EP_MGMT;
		ret = mbox_send(rtk->chan, &msg);
		if (ret < 0)
			return ret;
	}

	rtk->iop_pwr = APPLE_RTKIT_PWR_STATE_SLEEP;
	rtk->ap_pwr = APPLE_RTKIT_PWR_STATE_QUIESCED;

	ret = apple_rtkit_wait_pwr(rtk, &rtk->iop_pwr,
				   APPLE_RTKIT_PWR_STATE_ON,
				   APPLE_RTKIT_PWR_TIMEOUT_US);
	if (ret < 0)
		return ret;

	msg.msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_SET_AP_PWR_STATE) |
		FIELD_PREP(APPLE_RTKIT_MGMT_PWR_STATE, APPLE_RTKIT_PWR_STATE_ON);
	msg.msg1 = APPLE_RTKIT_EP_MGMT;
	ret = mbox_send(rtk->chan, &msg);
	if (ret < 0)
		return ret;

	for (i = 0; i < 4 && rtk->ap_pwr != APPLE_RTKIT_PWR_STATE_ON; i++) {
		ret = apple_rtkit_poll(rtk, 50000);
		if (ret == -ETIMEDOUT)
			continue;
		if (ret < 0)
			return ret;
	}
	/*
	 * Firmware that enters AP power ON without sending an acknowledgment
	 * still expects AP power to be quiesced on shutdown.
	 */
	rtk->ap_pwr = APPLE_RTKIT_PWR_STATE_ON;

	return 0;
}

static int apple_rtkit_boot_common(struct apple_rtkit *rtk, u32 system_eps,
				   bool retained_mtp)
{
	struct apple_mbox_msg msg;
	int endpoints[256];
	int nendpoints = 0;
	int endpoint;
	int min_ver, max_ver, want_ver;
	int msgtype;
	u64 reply;
	u32 bitmap, base;
	u32 seen_bases = 0;
	int i, ret;

	/*
	 * Ask firmware to initialize after starting the coprocessor.  Linux uses
	 * INIT rather than ON here; ON alone can complete the RTKit endpoint
	 * handshake without starting the helper's application protocol.
	 */
	msg.msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_SET_IOP_PWR_STATE) |
		FIELD_PREP(APPLE_RTKIT_MGMT_PWR_STATE, APPLE_RTKIT_PWR_STATE_INIT);
	msg.msg1 = APPLE_RTKIT_EP_MGMT;
	ret = mbox_send(rtk->chan, &msg);
	if (ret < 0)
		return ret;

	/* Wait for protocol version negotiation message. */
	ret = mbox_recv(rtk->chan, &msg, TIMEOUT_1SEC_US);
	if (ret < 0)
		return ret;

	endpoint = msg.msg1;
	msgtype = FIELD_GET(APPLE_RTKIT_MGMT_TYPE, msg.msg0);
	if (endpoint != APPLE_RTKIT_EP_MGMT) {
		printf("%s: unexpected endpoint %d\n", __func__, endpoint);
		return -EINVAL;
	}
	if (msgtype != APPLE_RTKIT_MGMT_HELLO) {
		printf("%s: unexpected message type %d\n", __func__, msgtype);
		return -EINVAL;
	}

	min_ver = FIELD_GET(APPLE_RTKIT_MGMT_HELLO_MINVER, msg.msg0);
	max_ver = FIELD_GET(APPLE_RTKIT_MGMT_HELLO_MAXVER, msg.msg0);
	if (min_ver > max_ver) {
		printf("%s: invalid firmware version range %d..%d\n",
		       __func__, min_ver, max_ver);
		return -EINVAL;
	}
	want_ver = min(APPLE_RTKIT_MAX_SUPPORTED_VERSION, max_ver);

	if (min_ver > APPLE_RTKIT_MAX_SUPPORTED_VERSION) {
		printf("%s: firmware min version %d is too new\n",
		       __func__, min_ver);
		return -ENOTSUPP;
	}

	if (max_ver < APPLE_RTKIT_MIN_SUPPORTED_VERSION) {
		printf("%s: firmware max version %d is too old\n",
		       __func__, max_ver);
		return -ENOTSUPP;
	}

	/* Ack version. */
	msg.msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_HELLO_REPLY) |
		FIELD_PREP(APPLE_RTKIT_MGMT_HELLO_MINVER, want_ver) |
		FIELD_PREP(APPLE_RTKIT_MGMT_HELLO_MAXVER, want_ver);
	msg.msg1 = APPLE_RTKIT_EP_MGMT;
	ret = mbox_send(rtk->chan, &msg);
	if (ret < 0)
		return ret;

wait_epmap:
	/* Wait for endpoint map message. */
	ret = mbox_recv(rtk->chan, &msg, TIMEOUT_1SEC_US);
	if (ret < 0)
		return ret;

	endpoint = msg.msg1;
	msgtype = FIELD_GET(APPLE_RTKIT_MGMT_TYPE, msg.msg0);
	if (endpoint != APPLE_RTKIT_EP_MGMT) {
		printf("%s: unexpected endpoint %d\n", __func__, endpoint);
		return -EINVAL;
	}
	if (msgtype != APPLE_RTKIT_MGMT_EPMAP) {
		printf("%s: unexpected message type %d\n", __func__, msgtype);
		return -EINVAL;
	}

	bitmap = FIELD_GET(APPLE_RTKIT_MGMT_EPMAP_BITMAP, msg.msg0);
	base = FIELD_GET(APPLE_RTKIT_MGMT_EPMAP_BASE, msg.msg0);
	if (base >= 8 || (seen_bases & BIT(base))) {
		printf("%s: duplicate or invalid endpoint map base %u\n",
		       __func__, base);
		return -EPROTO;
	}
	seen_bases |= BIT(base);
	for (i = 0; i < 32; i++) {
		if (bitmap & (1U << i)) {
			if (nendpoints >= ARRAY_SIZE(endpoints)) {
				printf("%s: endpoint map overflow\n", __func__);
				return -EPROTO;
			}
			endpoints[nendpoints++] = base * 32 + i;
		}
	}

	/* Ack endpoint map. */
	reply = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_EPMAP_REPLY) |
		FIELD_PREP(APPLE_RTKIT_MGMT_EPMAP_BASE, base);
	if (msg.msg0 & APPLE_RTKIT_MGMT_EPMAP_LAST)
		reply |= APPLE_RTKIT_MGMT_EPMAP_LAST;
	else
		reply |= APPLE_RTKIT_MGMT_EPMAP_REPLY_MORE;
	msg.msg0 = reply;
	msg.msg1 = APPLE_RTKIT_EP_MGMT;
	ret = mbox_send(rtk->chan, &msg);
	if (ret < 0)
		return ret;

	if (reply & APPLE_RTKIT_MGMT_EPMAP_REPLY_MORE)
		goto wait_epmap;

	if (of_machine_is_compatible("apple,t6050") ||
	    of_machine_is_compatible("apple,t8152"))
		return apple_rtkit_boot_t6050(rtk, endpoints, nendpoints,
					      system_eps);

	for (i = 0; i < nendpoints; i++) {
		/*
		 * Start advertised system endpoints as Linux does. MTP waits for
		 * them before announcing its DockChannel interfaces.
		 */
		if (endpoints[i] == APPLE_RTKIT_EP_MGMT)
			continue;
		if (endpoints[i] < 32 && !(system_eps & BIT(endpoints[i])))
			continue;

		/* Request endpoint. */
		msg.msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_STARTEP) |
			FIELD_PREP(APPLE_RTKIT_MGMT_STARTEP_EP, endpoints[i]) |
			APPLE_RTKIT_MGMT_STARTEP_FLAG;
		msg.msg1 = APPLE_RTKIT_EP_MGMT;
		ret = mbox_send(rtk->chan, &msg);
		if (ret < 0)
			return ret;
	}

	rtk->iop_pwr = APPLE_RTKIT_PWR_STATE_SLEEP;
	rtk->ap_pwr = APPLE_RTKIT_PWR_STATE_QUIESCED;

	ret = apple_rtkit_wait_pwr(rtk, &rtk->iop_pwr,
				   APPLE_RTKIT_PWR_STATE_ON,
				   APPLE_RTKIT_PWR_TIMEOUT_US);
	if (!retained_mtp || ret != -ETIMEDOUT)
		return ret;

	/*
	 * Some helpers only acknowledge IOP ON after AP ON. Signal readiness
	 * once, without reissuing INIT or resetting the running helper.
	 */
	ret = apple_rtkit_set_ap_power(rtk, APPLE_RTKIT_PWR_STATE_ON);
	if (ret)
		return ret;

	return apple_rtkit_wait_pwr(rtk, &rtk->iop_pwr,
				    APPLE_RTKIT_PWR_STATE_ON,
				    APPLE_RTKIT_PWR_TIMEOUT_US);
}

int apple_rtkit_boot(struct apple_rtkit *rtk)
{
	return apple_rtkit_boot_common(rtk, ~0U, false);
}

int apple_rtkit_set_ap_power(struct apple_rtkit *rtk, int pwrstate)
{
	struct apple_mbox_msg msg;
	int ret;

	if (rtk->ap_pwr == pwrstate)
		return 0;

	msg.msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_SET_AP_PWR_STATE) |
		FIELD_PREP(APPLE_RTKIT_MGMT_PWR_STATE, pwrstate);
	msg.msg1 = APPLE_RTKIT_EP_MGMT;
	ret = mbox_send(rtk->chan, &msg);
	if (ret < 0)
		return ret;

	return apple_rtkit_wait_pwr(rtk, &rtk->ap_pwr, pwrstate,
				    APPLE_RTKIT_PWR_TIMEOUT_US);
}

void apple_rtkit_set_app(struct apple_rtkit *rtk, int endpoint, apple_rtkit_app_rx rx)
{
	rtk->app_ep = endpoint;
	rtk->app_rx = rx;
}

int apple_rtkit_start_app(struct apple_rtkit *rtk)
{
	struct apple_mbox_msg msg = {
		.msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_STARTEP) |
			FIELD_PREP(APPLE_RTKIT_MGMT_STARTEP_EP, rtk->app_ep) |
			APPLE_RTKIT_MGMT_STARTEP_FLAG,
		.msg1 = APPLE_RTKIT_EP_MGMT,
	};

	return mbox_send(rtk->chan, &msg);
}

int apple_rtkit_send_app(struct apple_rtkit *rtk, u64 message)
{
	struct apple_mbox_msg msg = { .msg0 = message, .msg1 = rtk->app_ep };

	return mbox_send(rtk->chan, &msg);
}

int apple_rtkit_boot_retained_mtp(struct apple_rtkit *rtk)
{
	/* Leave debug, syslog and tracekit off across the OS boundary. */
	return apple_rtkit_boot_common(rtk, ~(u32)(BIT(2) | BIT(3) | BIT(10)), true);
}

int apple_rtkit_shutdown(struct apple_rtkit *rtk, int pwrstate)
{
	struct apple_mbox_msg msg;
	int ret;

	if (rtk->ap_pwr != APPLE_RTKIT_PWR_STATE_QUIESCED) {
		ret = apple_rtkit_set_ap_power(rtk, APPLE_RTKIT_PWR_STATE_QUIESCED);
		if (ret < 0)
			return ret;
	}

	msg.msg0 = FIELD_PREP(APPLE_RTKIT_MGMT_TYPE, APPLE_RTKIT_MGMT_SET_IOP_PWR_STATE) |
		FIELD_PREP(APPLE_RTKIT_MGMT_PWR_STATE, pwrstate);
	msg.msg1 = APPLE_RTKIT_EP_MGMT;
	ret = mbox_send(rtk->chan, &msg);
	if (ret < 0)
		return ret;

	return apple_rtkit_wait_pwr(rtk, &rtk->iop_pwr, pwrstate,
				    APPLE_RTKIT_PWR_TIMEOUT_US);
}
