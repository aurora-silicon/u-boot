// SPDX-License-Identifier: GPL-2.0+
/*
 * (C) Copyright 2021 Mark Kettenis <kettenis@openbsd.org>
 */

#define APPLE_RTKIT_PWR_STATE_SLEEP	0x01
#define APPLE_RTKIT_PWR_STATE_QUIESCED	0x10
#define APPLE_RTKIT_PWR_STATE_ON	0x20
#define APPLE_RTKIT_PWR_STATE_INIT	0x220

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

/* A message on the application endpoint, from within apple_rtkit_poll(). */
typedef void (*apple_rtkit_app_rx)(void *cookie, u64 message);

#include <dm/ofnode.h>

struct apple_rtkit;
struct mbox_chan;

struct apple_rtkit *apple_rtkit_init(struct mbox_chan *chan, void *cookie,
				     apple_rtkit_shmem_setup shmem_setup,
				     apple_rtkit_shmem_destroy shmem_destroy);
void apple_rtkit_free(struct apple_rtkit *rtk);
int apple_rtkit_get_buffers(struct apple_rtkit *rtk,
			   struct apple_rtkit_buffer *buffers, size_t count);
int apple_rtkit_boot(struct apple_rtkit *rtk);
int apple_rtkit_boot_retained_mtp(struct apple_rtkit *rtk);
int apple_rtkit_set_ap_power(struct apple_rtkit *rtk, int pwrstate);
int apple_rtkit_poll(struct apple_rtkit *rtk, ulong timeout);
/*
 * Take the messages of one application endpoint. Set it before boot: the
 * session then also echoes OSLog counters, as an OS that inherits it expects.
 * Start the endpoint after boot.
 */
void apple_rtkit_set_app(struct apple_rtkit *rtk, int endpoint, apple_rtkit_app_rx rx);
int apple_rtkit_start_app(struct apple_rtkit *rtk);
int apple_rtkit_send_app(struct apple_rtkit *rtk, u64 message);
int apple_rtkit_shutdown(struct apple_rtkit *rtk, int pwrstate);

int apple_rtkit_helper_poll(struct udevice *dev, ulong timeout);
/* Only publish a J713 session after its first HID discovery header is pending. */
void apple_rtkit_helper_input_ready(struct udevice *dev);
bool apple_rtkit_helper_input_prepared(struct udevice *dev);
bool apple_rtkit_helper_input_retained(struct udevice *dev);
void apple_rtkit_helper_input_failed(struct udevice *dev);

ofnode apple_mtp_input(ofnode helper);
bool apple_rtkit_helper_allowed(ofnode node);
bool apple_rtkit_helper_live(ofnode node);
#if IS_ENABLED(CONFIG_APPLE_MTP_KEYB)
bool apple_rtkit_helper_keeps_running(ofnode node);
bool apple_rtkit_helper_any_keeps_running(void);
/* The OS takes this helper's running session in the retained form. */
bool apple_rtkit_helper_retained(ofnode node);
#else
static inline bool apple_rtkit_helper_retained(ofnode node) { return false; }
static inline bool apple_rtkit_helper_keeps_running(ofnode node) { return false; }
static inline bool apple_rtkit_helper_any_keeps_running(void) { return false; }
#endif
/* The SCMMailbox keyboard (T8152), which has no helper node. */
#if IS_ENABLED(CONFIG_APPLE_MTP_KEYB)
ofnode apple_mtp_scm_node(void);
int apple_mtp_scm_start(void);
/* An error means that the OS must not be started with this device tree. */
int apple_mtp_scm_fdt_fixup(void *blob);
#else
static inline ofnode apple_mtp_scm_node(void) { return ofnode_null(); }
static inline int apple_mtp_scm_fdt_fixup(void *blob) { return 0; }
#endif
/* Describe a helper the OS must adopt while it runs (OS device tree fixup). */
int apple_rtkit_helper_fdt_fixup(void *blob);
