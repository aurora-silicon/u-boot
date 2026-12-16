# SPDX-License-Identifier: GPL-2.0+
"""Host regression for control transfers with a short data stage."""

from pathlib import Path
import subprocess


def test_xhci_control_status(tmp_path):
    """Replay the event loop with an interrupt between data and status."""
    root = Path(__file__).resolve().parents[3]
    src = (root / 'drivers/usb/host/xhci-ring.c').read_text()

    def function(signature):
        start = src.index(signature)
        return src[start:src.index('\n}', start) + 2] + '\n'

    tx = function('int xhci_ctrl_tx(')
    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef uint32_t u32;
struct usb_device { unsigned long status; int act_len; };
union xhci_trb { struct { u32 flags, transfer_len; } trans_event; };
enum { COMP_SUCCESS = 1, COMP_DB_ERR, COMP_BABBLE, COMP_TX_ERR,
       COMP_TRB_ERR, COMP_STALL, COMP_SHORT_TX = 13 };
enum { USB_ST_STALLED = 2, USB_ST_BUF_ERR = 4, USB_ST_BABBLE_DET = 8,
       USB_ST_NAK_REC = 16, USB_ST_NOT_PROC = 0x80000000U };
#define le32_to_cpu(v) (v)
#define GET_COMP_CODE(v) ((v) >> 24)
#define EVENT_TRB_LEN(v) ((v) & 0xffffff)
#define TRB_TO_SLOT_ID(v) ((v) >> 24)
#define TRB_TO_EP_INDEX(v) ((((v) >> 16) & 31) - 1)
#define BUG_ON(v) assert(!(v))
#define min(a, b) ((a) < (b) ? (a) : (b))
#define debug(...) ((void)0)
#define iommu_dma_mapping_error(addr) false
#define xhci_inval_cache(...) ((void)0)
#define xhci_dma_unmap(...) (++unmaps)
#define reset_ep(...) (++resets)
#define abort_td(...) (++aborts)

#define SLOT_ONE_EP(index) ((1U << 24) | (((index) + 1U) << 16))
static int next, count, unmaps, resets, aborts, reports;
static union xhci_trb trbs[3];
#define xhci_wait_for_event(ctrl, type) (next < count ? &trbs[next] : NULL)
static void acknowledge(void)
{
    assert(next < count);
    /* The controller can reuse an acknowledged event immediately. */
    trbs[next++].trans_event.transfer_len = 0;
}
#define xhci_acknowledge_event(ctrl) acknowledge()
#define xhci_stash_int_event(ctrl, event) (acknowledge(), ++reports, true)
'''
    harness += function('static void record_transfer_result_raw(')
    harness += function('static void record_transfer_result(')
    harness += r'''
static int complete(struct usb_device *udev)
{
    int slot_id = 1, ep_index = 0, length = 64;
    union xhci_trb *event;
    u32 field;
'''
    # Keep the driver's own initial state, omitting the transfer setup.
    harness += ''.join(line + '\n' for line in tx.split('again_ctrl:')[0].splitlines()
                       if line.startswith('\tbool '))
    harness += tx[tx.index('again_ctrl:'):]
    harness += r'''
static void check(int code, int rc, int reset, u32 residual)
{
    struct usb_device dev = {0};

    next = unmaps = resets = aborts = reports = 0;
    count = code ? 3 : 2;
    trbs[0].trans_event.flags = trbs[2].trans_event.flags = SLOT_ONE_EP(0);
    trbs[1].trans_event.flags = SLOT_ONE_EP(2);
    trbs[0].trans_event.transfer_len = (COMP_SHORT_TX << 24) | 46;
    trbs[1].trans_event.transfer_len = COMP_SUCCESS << 24;
    trbs[2].trans_event.transfer_len = (code << 24) | residual;

    assert(complete(&dev) == rc);
    assert((dev.status == 0) == (code == COMP_SUCCESS));
    assert((dev.status == USB_ST_STALLED) == (code == COMP_STALL));
    assert(dev.act_len == (code ? 18 : 0));
    assert(resets == reset && aborts == !code);
    assert(next == count && reports == 1 && unmaps == 1);
}

int main(void)
{
    check(COMP_SUCCESS, 0, 0, 0);
    /* The status event carries no data, even with a residual. */
    check(COMP_SUCCESS, 0, 0, 46);
    check(COMP_STALL, -EPIPE, 1, 0);
    check(COMP_STALL, -EPIPE, 1, 46);
    /* usb_control_msg checks dev.status when the driver returns zero. */
    check(COMP_TX_ERR, 0, 0, 0);
    check(COMP_TX_ERR, 0, 0, 46);
    check(0, -ETIMEDOUT, 0, 0);
}
'''
    source = tmp_path / 'control.c'
    binary = tmp_path / 'control'
    source.write_text(harness)
    subprocess.run(['cc', '-Wall', '-Werror', str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
