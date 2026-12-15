// SPDX-License-Identifier: GPL-2.0+
/*
 * Copyright 2022 Google LLC
 * Written by Simon Glass <sjg@chromium.org>
 */

#include <dm.h>
#include <mapmem.h>
#include <tpm_api.h>
#include <tpm_tcg2.h>
#include <dm/test.h>
#include <test/test.h>
#include <test/ut.h>

/*
 * get_tpm_version() - Get a TPM of the given version
 *
 * @version: Version to get
 * @devp: Returns the TPM device
 * Returns: 0 if OK, -ENODEV if not found
 */
static int get_tpm_version(enum tpm_version version, struct udevice **devp)
{
	struct udevice *dev;

	/*
	 * For now we have to probe each TPM, since the version is set up in
	 * of_to_plat(). We could require TPMs to declare their version when
	 * probed, to avoid this
	 */
	uclass_foreach_dev_probe(UCLASS_TPM, dev) {
		if (tpm_get_version(dev) == version) {
			*devp = dev;
			return 0;
		}
	}

	return -ENODEV;
}

/* Basic test of initing a TPM */
static int test_tpm_init(struct unit_test_state *uts, enum tpm_version version)
{
	struct udevice *dev;

	/* check probe success */
	ut_assertok(get_tpm_version(version, &dev));

	ut_assertok(tpm_init(dev));

	return 0;
}

static int dm_test_tpm_init(struct unit_test_state *uts)
{
	ut_assertok(test_tpm_init(uts, TPM_V1));
	ut_assertok(test_tpm_init(uts, TPM_V2));

	return 0;
}
DM_TEST(dm_test_tpm_init, UTF_SCAN_FDT);

/* check TPM startup */
static int check_tpm_startup(struct unit_test_state *uts,
			     enum tpm_version version)
{
	struct udevice *dev;

	/* check probe success */
	ut_assertok(get_tpm_version(version, &dev));

	ut_assertok(tpm_init(dev));
	ut_assertok(tpm_startup(dev, TPM_ST_CLEAR));

	return 0;
}

/* test TPM startup */
static int dm_test_tpm_startup(struct unit_test_state *uts)
{
	ut_assertok(check_tpm_startup(uts, TPM_V1));
	ut_assertok(check_tpm_startup(uts, TPM_V2));

	return 0;
}
DM_TEST(dm_test_tpm_startup, UTF_SCAN_FDT);

static int check_tpm_self_test_full(struct unit_test_state *uts,
				    enum tpm_version version)
{
	struct udevice *dev;

	ut_assertok(check_tpm_startup(uts, version));

	ut_assertok(get_tpm_version(version, &dev));
	ut_assertok(tpm_self_test_full(dev));

	return 0;
}

/* Test TPM self-test full */
static int dm_test_tpm_self_test_full(struct unit_test_state *uts)
{
	ut_assertok(check_tpm_self_test_full(uts, TPM_V1));
	ut_assertok(check_tpm_self_test_full(uts, TPM_V2));

	return 0;
}
DM_TEST(dm_test_tpm_self_test_full, UTF_SCAN_FDT);

/* Test TPM self-test continue */
static int test_tpm_self_test_cont(struct unit_test_state *uts,
				   enum tpm_version version)
{
	struct udevice *dev;

	/* check probe success */
	ut_assertok(get_tpm_version(version, &dev));

	ut_assertok(tpm_init(dev));
	ut_assertok(tpm_startup(dev, TPM_ST_CLEAR));
	ut_assertok(tpm_continue_self_test(dev));

	return 0;
}

static int dm_test_tpm_self_test_cont(struct unit_test_state *uts)
{
	ut_assertok(test_tpm_self_test_cont(uts, TPM_V1));
	ut_assertok(test_tpm_self_test_cont(uts, TPM_V2));

	return 0;
}
DM_TEST(dm_test_tpm_self_test_cont, UTF_SCAN_FDT);

/* Test report_state */
static int dm_test_tpm_report_state(struct unit_test_state *uts)
{
	struct udevice *dev;
	char buf[50];

	/* check probe success */
	ut_assertok(get_tpm_version(TPM_V2, &dev));

	ut_assert(tpm_report_state(dev, buf, sizeof(buf)));
	ut_asserteq_str("init_done=0", buf);

	ut_assertok(tpm_auto_start(dev));

	ut_assert(tpm_report_state(dev, buf, sizeof(buf)));
	ut_asserteq_str("init_done=1", buf);

	return 0;
}
DM_TEST(dm_test_tpm_report_state, UTF_SCAN_FDT);

/**
 * test_tpm_autostart() - check the tpm_auto_start() call
 *
 * @uts: Unit test state
 * @version: TPM version to use
 * @reinit: true to call tpm_init() first
 * Returns 0 if OK, non-zero on failure
 */
static int test_tpm_autostart(struct unit_test_state *uts,
			      enum tpm_version version, bool reinit)
{
	struct udevice *dev;

	/* check probe success */
	ut_assertok(get_tpm_version(version, &dev));

	if (reinit)
		ut_assertok(tpm_init(dev));

	/*
	 * tpm_auto_start will rerun tpm_init() if reinit, but handles the
	 * -EBUSY return code internally.
	 */
	ut_assertok(tpm_auto_start(dev));

	return 0;
}

static int dm_test_tpm_autostart(struct unit_test_state *uts)
{
	ut_assertok(test_tpm_autostart(uts, TPM_V1, false));
	ut_assertok(test_tpm_autostart(uts, TPM_V2, false));

	return 0;
}
DM_TEST(dm_test_tpm_autostart, UTF_SCAN_FDT);

static int dm_test_tpm_autostart_reinit(struct unit_test_state *uts)
{
	ut_assertok(test_tpm_autostart(uts, TPM_V1, true));
	ut_assertok(test_tpm_autostart(uts, TPM_V2, true));

	return 0;
}
DM_TEST(dm_test_tpm_autostart_reinit, UTF_SCAN_FDT);

/* A previous stage can advertise the capacity of a zero-filled log. */
static int dm_test_tpm_log_handoff(struct unit_test_state *uts)
{
	struct tpml_digest_values pcr = {
		.count = 1,
		.digests[0].hash_alg = TPM2_ALG_SHA256,
	};
	static const u8 version[] = "previous stage";
	struct tcg2_event_log first = {};
	u8 before[TPM2_SHA256_DIGEST_SIZE], copy[256];
	struct tcg2_event_log next = {
		.log = copy,
		.log_size = sizeof(copy),
	};
	struct udevice *dev;
	u32 header_size;

	if (!IS_ENABLED(CONFIG_MEASURED_BOOT) &&
	    !IS_ENABLED(CONFIG_EFI_TCG2_PROTOCOL))
		return -EAGAIN;

	ut_assertok(get_tpm_version(TPM_V2, &dev));
	ut_assertok(tpm_auto_start(dev));
	ut_assertok(tcg2_log_prepare_buffer(dev, &first, true));
	ut_assertnonnull(first.log);
	ut_assert(first.log_size > sizeof(copy));
	header_size = first.log_position;
	memset(first.log + header_size, 0, first.log_size - header_size);

	ut_assertok(tcg2_measure_event(dev, &first, 0, EV_S_CRTM_VERSION,
				       sizeof(version), version));
	ut_assert(first.log_position <= sizeof(copy));
	ut_assertok(tcg2_pcr_read(dev, 0, &pcr));
	memcpy(before, pcr.digests[0].digest.sha256, sizeof(before));

	/* Never treat a nonzero trailer as padding. */
	first.log[first.log_size - 1] = 1;
	ut_assertok(tcg2_log_prepare_buffer(dev, &next, false));
	ut_assert(!next.found);
	first.log[first.log_size - 1] = 0;

	/* The caller needs room for the prefix, not the full reservation. */
	next.log_size = first.log_position - 1;
	ut_asserteq(-ENOBUFS, tcg2_log_prepare_buffer(dev, &next, false));
	next.log_size = first.log_position;

	/* Import just the used prefix without extending PCR 0 again. */
	ut_assertok(tcg2_log_prepare_buffer(dev, &next, false));
	ut_assert(next.found);
	ut_asserteq(first.log_position, next.log_position);
	ut_asserteq_mem(first.log, copy, first.log_position);
	ut_assertok(tcg2_pcr_read(dev, 0, &pcr));
	ut_asserteq_mem(before, pcr.digests[0].digest.sha256, sizeof(before));

	/* A header alone is insufficient even with PCR 0 extended. */
	memset(first.log + header_size, 0, first.log_position - header_size);
	ut_assertok(tcg2_log_prepare_buffer(dev, &next, false));
	ut_assert(!next.found);
	memset(first.log, 0, header_size);
	unmap_physmem(first.log, MAP_NOCACHE);

	return 0;
}

DM_TEST(dm_test_tpm_log_handoff, UTF_SCAN_FDT);
