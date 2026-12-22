// SPDX-License-Identifier: GPL-2.0+
/*
 * Tests for NVMe controller setup failures, using a controller in memory
 */

#include <dm.h>
#include <malloc.h>
#include <asm/test.h>
#include <dm/device-internal.h>
#include <dm/lists.h>
#include <dm/root.h>
#include <dm/test.h>
#include <test/test.h>
#include <test/ut.h>
#include "../../drivers/nvme/nvme.h"

#define FAKE_LBA_SHIFT	9	/* 512-byte blocks */

/**
 * struct fake_nvme - controller registers, and the failure to simulate
 *
 * @bar:	Controller registers
 * @regs:	Pads @bar to 4 KiB, where the doorbells start
 * @doorbells:	Doorbell registers
 * @fail_qid:	Queue whose setup_queue() fails, -1 for none
 * @fail_nsid:	Namespace whose Identify fails, 0 for none
 * @commands:	Number of commands submitted
 */
static struct fake_nvme {
	union {
		struct nvme_bar bar;
		u8 regs[4096];
	};
	u32 doorbells[2 * NVME_Q_NUM];
	int fail_qid;
	int fail_nsid;
	int commands;
} fake;

static int fake_nvme_setup_queue(struct nvme_queue *nvmeq)
{
	return nvmeq->qid == fake.fail_qid ? -ENOMEM : 0;
}

static void fake_nvme_submit_cmd(struct nvme_queue *nvmeq,
				 struct nvme_command *cmd)
{
	struct nvme_completion *cqe = &nvmeq->cqes[nvmeq->cq_head];
	void *buf = (void *)(ulong)le64_to_cpu(cmd->common.prp1);
	int nsid = le32_to_cpu(cmd->common.nsid);
	u16 status = 0;

	fake.commands++;
	cqe->result = 0;
	if (nvmeq->qid == NVME_ADMIN_Q &&
	    cmd->common.opcode == nvme_admin_identify) {
		if (le32_to_cpu(cmd->identify.cns) == 1) {
			struct nvme_id_ctrl *ctrl = buf;

			memset(ctrl, '\0', sizeof(*ctrl));
			ctrl->nn = cpu_to_le32(2);
		} else if (nsid == fake.fail_nsid) {
			status = NVME_SC_INTERNAL;
		} else {
			struct nvme_id_ns *id = buf;

			memset(id, '\0', sizeof(*id));
			id->nsze = cpu_to_le64(16);
			id->lbaf[0].ds = FAKE_LBA_SHIFT;
		}
	} else if (nvmeq->qid == NVME_IO_Q &&
		   cmd->common.opcode == nvme_cmd_read) {
		/* An empty disk; the block count in the command is zero-based */
		memset(buf, '\0',
		       (le16_to_cpu(cmd->rw.length) + 1) << FAKE_LBA_SHIFT);
	}
	cqe->status = cpu_to_le16(status << 1 | nvmeq->cq_phase);
}

static void fake_nvme_complete_cmd(struct nvme_queue *nvmeq,
				   struct nvme_command *cmd)
{
	if (++nvmeq->sq_tail == nvmeq->q_depth)
		nvmeq->sq_tail = 0;
}

/* The controller becomes ready, or stops, as soon as it is asked to */
static int fake_nvme_poll(struct nvme_dev *ndev)
{
	fake.bar.csts = fake.bar.cc & NVME_CC_ENABLE ? NVME_CSTS_RDY : 0;

	return 0;
}

static int fake_nvme_probe(struct udevice *dev)
{
	struct nvme_dev *ndev = dev_get_priv(dev);

	ndev->bar = &fake.bar;

	return nvme_init(dev);
}

static const struct nvme_ops fake_nvme_ops = {
	.setup_queue	= fake_nvme_setup_queue,
	.submit_cmd	= fake_nvme_submit_cmd,
	.complete_cmd	= fake_nvme_complete_cmd,
	.poll		= fake_nvme_poll,
};

U_BOOT_DRIVER(fake_nvme) = {
	.name		= "fake_nvme",
	.id		= UCLASS_NVME,
	.probe		= fake_nvme_probe,
	.ops		= &fake_nvme_ops,
	.priv_auto	= sizeof(struct nvme_dev),
};

static int fake_nvme_bind(struct unit_test_state *uts, struct udevice **devp)
{
	sandbox_set_enable_memio(true);
	memset(&fake, '\0', sizeof(fake));
	/* 64 queue entries, 500 ms to become ready */
	fake.bar.cap = 63 | 1 << 24;
	fake.fail_qid = -1;
	ut_assertok(device_bind_driver(dm_root(), "fake_nvme", "fake_nvme",
				       devp));

	return 0;
}

/* Both namespaces come up when nothing fails */
static int dm_test_nvme_init(struct unit_test_state *uts)
{
	struct udevice *dev, *blk;

	ut_assertok(fake_nvme_bind(uts, &dev));
	ut_assertok(device_probe(dev));
	ut_assertok(device_find_child_by_name(dev, "fake_nvme.blk#1", &blk));
	ut_assertok(device_find_child_by_name(dev, "fake_nvme.blk#2", &blk));
	ut_assert(fake.bar.cc & NVME_CC_ENABLE);

	return 0;
}
DM_TEST(dm_test_nvme_init, 0);

/* A queue that the controller driver could not set up is never used */
static int dm_test_nvme_setup_queue_fail(struct unit_test_state *uts)
{
	struct udevice *dev;
	ulong mem_start;

	ut_assertok(fake_nvme_bind(uts, &dev));

	mem_start = ut_check_delta(0);
	fake.fail_qid = NVME_ADMIN_Q;
	ut_asserteq(-ENOMEM, device_probe(dev));
	ut_asserteq(0, fake.commands);
	ut_asserteq(0, ut_check_delta(mem_start));

	fake.fail_qid = NVME_IO_Q;
	ut_asserteq(-ENOMEM, device_probe(dev));
	/* Set Features only: the queue was not created */
	ut_asserteq(1, fake.commands);

	return 0;
}
DM_TEST(dm_test_nvme_setup_queue_fail, 0);

/* A failure after the first namespace leaves no block device behind */
static int dm_test_nvme_namespace_fail(struct unit_test_state *uts)
{
	struct udevice *dev;

	ut_assertok(fake_nvme_bind(uts, &dev));
	fake.fail_nsid = 2;
	ut_asserteq(-EIO, device_probe(dev));
	ut_assert(!device_has_children(dev));

	return 0;
}
DM_TEST(dm_test_nvme_namespace_fail, 0);
