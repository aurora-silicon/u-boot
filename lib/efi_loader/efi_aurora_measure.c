// SPDX-License-Identifier: GPL-2.0+
/*
 * Record every EFI image U-Boot loads in /chosen/aurora,boot-security of the
 * device tree it hands to the OS, next to the entries the aura stages before
 * it wrote (measurement@N: stage, policy, component, verdict, sha256).
 *
 * There is no TPM on these machines, so this is a log, not a quote: it is
 * as trustworthy as the stages that wrote it, and only says "verified" for
 * a chain where every stage enforced its signature checks.
 */

#define LOG_CATEGORY LOGC_EFI

#include <asm/global_data.h>
#include <efi_loader.h>
#include <fdt_support.h>
#include <log.h>
#include <linux/libfdt.h>
#include <u-boot/sha256.h>

DECLARE_GLOBAL_DATA_PTR;

struct aurora_measurement {
	u8 digest[SHA256_SUM_LEN];
	bool enforcing;
	bool audit;
	bool authenticated;
};

#define AURORA_MAX_IMAGES 8
static struct aurora_measurement pending[AURORA_MAX_IMAGES];
static int pending_cnt;

/* Under audit nothing was refused, so this link never counts as verified. */
static const char *chain_state(const char *prev, bool enforcing, bool passed)
{
	if (!enforcing || !passed)
		return prev && (!strcmp(prev, "verified") ||
				!strcmp(prev, "partial")) ?
		       "partial" : "unverified";
	return prev && !strcmp(prev, "verified") ? "verified" : "partial";
}

/* Copy of a string property of the record node, to put back on failure */
struct saved_prop {
	const char *name;
	bool present;
	char val[64];
};

static void save_prop(const void *fdt, int node, struct saved_prop *sp)
{
	int len;
	const char *v = fdt_getprop(fdt, node, sp->name, &len);

	sp->present = v && len > 0 && len <= (int)sizeof(sp->val) &&
		      !v[len - 1];
	if (sp->present)
		memcpy(sp->val, v, len);
}

static void restore_prop(void *fdt, int node, const struct saved_prop *sp)
{
	if (sp->present)
		fdt_setprop_string(fdt, node, sp->name, sp->val);
	else
		fdt_delprop(fdt, node, sp->name);
}

static int record_node(const void *fdt)
{
	int chosen = fdt_path_offset(fdt, "/chosen");

	if (chosen < 0)
		return chosen;
	return fdt_subnode_offset(fdt, chosen, "aurora,boot-security");
}

static int copy_props(void *dst, int dst_node, const void *src, int src_node)
{
	int prop;

	fdt_for_each_property_offset(prop, src, src_node) {
		const char *name;
		const void *val;
		int len, ret;

		val = fdt_getprop_by_offset(src, prop, &name, &len);
		if (!val)
			return len;
		ret = fdt_setprop(dst, dst_node, name, val, len);
		if (ret)
			return ret;
	}
	return 0;
}

/*
 * Carry aura's pre-U-Boot /chosen/aurora,boot-security record from the control
 * tree into a replacement OS tree that does not have one yet. On error the
 * partial node is removed so the tree never ends up half-copied.
 */
static int copy_aura_record(void *fdt)
{
	const void *src = gd ? gd->fdt_blob : NULL;
	int src_node, chosen, dst_node, src_sub, count = 0, i, ret;

	if (!src || src == fdt || fdt_check_header(src))
		return 0;
	if (record_node(fdt) >= 0)
		return 0;
	src_node = record_node(src);
	if (src_node < 0)
		return 0;
	chosen = fdt_path_offset(fdt, "/chosen");
	if (chosen < 0)
		return chosen;

	dst_node = fdt_add_subnode(fdt, chosen, "aurora,boot-security");
	if (dst_node < 0)
		return dst_node;
	ret = copy_props(fdt, dst_node, src, src_node);
	if (ret)
		goto undo;

	/* fdt_add_subnode() prepends, so copy subnodes back-to-front to keep order */
	fdt_for_each_subnode(src_sub, src, src_node)
		count++;
	for (i = count - 1; i >= 0; i--) {
		const char *name;
		int idx = 0, dst_sub;

		src_sub = -1;
		fdt_for_each_subnode(src_sub, src, src_node) {
			if (idx++ == i)
				break;
		}
		if (src_sub < 0) {
			ret = -FDT_ERR_BADSTRUCTURE;
			goto undo;
		}
		name = fdt_get_name(src, src_sub, NULL);
		if (!name) {
			ret = -FDT_ERR_BADSTRUCTURE;
			goto undo;
		}
		dst_node = record_node(fdt);
		if (dst_node < 0) {
			ret = dst_node;
			goto undo;
		}
		dst_sub = fdt_add_subnode(fdt, dst_node, name);
		if (dst_sub < 0) {
			ret = dst_sub;
			goto undo;
		}
		ret = copy_props(fdt, dst_sub, src, src_sub);
		if (ret)
			goto undo;
	}
	return 0;
undo:
	dst_node = record_node(fdt);
	if (dst_node >= 0)
		fdt_del_node(fdt, dst_node);
	return ret;
}

static bool entry_matches(const void *fdt, int sub,
			  const struct aurora_measurement *m)
{
	const char *s, *want_policy, *want_verdict;
	const void *hash;
	int len;

	s = fdt_getprop(fdt, sub, "component", &len);
	if (!s || len != sizeof("efi-image") || strcmp(s, "efi-image"))
		return false;

	want_policy = m->enforcing ? "enforce" : m->audit ? "audit" : "off";
	s = fdt_getprop(fdt, sub, "policy", &len);
	if (!s || len != (int)strlen(want_policy) + 1 || strcmp(s, want_policy))
		return false;

	want_verdict = !m->enforcing && !m->audit ? "measured" :
		       m->authenticated ? "verified" : "bad-signature";
	s = fdt_getprop(fdt, sub, "verdict", &len);
	if (!s || len != (int)strlen(want_verdict) + 1 || strcmp(s, want_verdict))
		return false;

	hash = fdt_getprop(fdt, sub, "sha256", &len);
	return hash && len == SHA256_SUM_LEN &&
	       !memcmp(hash, m->digest, SHA256_SUM_LEN);
}

/*
 * Count how many leading pending[] U-Boot records are already in @fdt.
 * Inspecting the tree itself (in ascending reg order) avoids missing records
 * when a replacement tree reuses the old address and avoids duplicates when
 * an already-flushed tree is copied or fixed up again.
 */
static int count_flushed(const void *fdt)
{
	int node = record_node(fdt);
	int matched = 0;
	s64 prev_reg = -1;

	if (node < 0)
		return 0;

	while (matched < pending_cnt) {
		int sub, best_sub = -1;
		u32 best_reg = 0;

		fdt_for_each_subnode(sub, fdt, node) {
			const char *stage;
			const fdt32_t *regp;
			int len;
			u32 reg;

			stage = fdt_getprop(fdt, sub, "stage", &len);
			if (!stage || len != sizeof("u-boot") ||
			    strcmp(stage, "u-boot"))
				continue;
			regp = fdt_getprop(fdt, sub, "reg", &len);
			if (!regp || len != sizeof(*regp))
				continue;
			reg = fdt32_to_cpu(*regp);
			if ((s64)reg <= prev_reg)
				continue;
			if (best_sub < 0 || reg < best_reg) {
				best_sub = sub;
				best_reg = reg;
			}
		}
		if (best_sub < 0 ||
		    !entry_matches(fdt, best_sub, &pending[matched]))
			break;
		prev_reg = best_reg;
		matched++;
	}

	return matched;
}

static int add_one(void *fdt, const struct aurora_measurement *m)
{
	struct saved_prop state = { .name = "state" };
	struct saved_prop uefi = { .name = "uefi-secure-boot" };
	char name[24];
	int chosen, node, e, idx = 0, ret;

	chosen = fdt_path_offset(fdt, "/chosen");
	if (chosen < 0)
		return chosen;
	node = fdt_subnode_offset(fdt, chosen, "aurora,boot-security");
	if (node < 0) {
		node = fdt_add_subnode(fdt, chosen, "aurora,boot-security");
		if (node < 0)
			return node;
		ret = fdt_setprop_string(fdt, node, "compatible",
					 "aurora,boot-security-v1");
		if (!ret)
			ret = fdt_setprop_u32(fdt, node, "#address-cells", 1);
		if (!ret)
			ret = fdt_setprop_u32(fdt, node, "#size-cells", 0);
		if (ret) {
			fdt_del_node(fdt, node);
			return ret;
		}
	}
	for (e = fdt_first_subnode(fdt, node); e >= 0;
	     e = fdt_next_subnode(fdt, e))
		idx++;

	/*
	 * A record is written whole or not at all, and the node's summary
	 * keeps describing the records that are there: a retry must not find
	 * half of one.
	 */
	save_prop(fdt, node, &state);
	save_prop(fdt, node, &uefi);
	snprintf(name, sizeof(name), "measurement@%d", idx);
	e = fdt_add_subnode(fdt, node, name);
	if (e < 0)
		return e;
	ret = fdt_setprop_u32(fdt, e, "reg", idx);
	if (!ret)
		ret = fdt_setprop_string(fdt, e, "stage", "u-boot");
	if (!ret)
		ret = fdt_setprop_string(fdt, e, "policy", m->enforcing ? "enforce" :
					 m->audit ? "audit" : "off");
	if (!ret)
		ret = fdt_setprop_string(fdt, e, "component", "efi-image");
	if (!ret)
		ret = fdt_setprop_string(fdt, e, "verdict",
					 !m->enforcing && !m->audit ? "measured" :
					 m->authenticated ? "verified" : "bad-signature");
	if (!ret)
		ret = fdt_setprop(fdt, e, "sha256", m->digest, sizeof(m->digest));
	if (ret)
		goto undo;

	/* offsets moved with the new node: look the parent up again */
	node = record_node(fdt);
	ret = fdt_setprop_string(fdt, node, "state",
				 chain_state(state.present ? state.val : NULL,
					     m->enforcing, m->authenticated));
	if (!ret)
		ret = fdt_setprop_string(fdt, node, "uefi-secure-boot",
					 m->enforcing ? "enforcing" :
					 m->audit ? "audit" : "off");
	if (!ret)
		return 0;
undo:
	/* dropping the record frees more than the summary can need */
	node = record_node(fdt);
	e = fdt_subnode_offset(fdt, node, name);
	if (e >= 0)
		fdt_del_node(fdt, e);
	node = record_node(fdt);
	restore_prop(fdt, node, &state);
	restore_prop(fdt, node, &uefi);
	return ret;
}

/*
 * Give the boot record a fixed room back after image_setup_libfdt() shrinks
 * the tree to its last page, without growing past @alloc_size.
 */
void efi_aurora_reserve_room(void *fdt, size_t alloc_size)
{
	ulong off, want;

	if (!fdt || fdt_check_header(fdt))
		return;
	/* what fdt_shrink_to_minimum() will ask for (page aligned end) */
	off = (uintptr_t)fdt & (EFI_PAGE_SIZE - 1);
	want = ALIGN(fdt_off_dt_strings(fdt) +
		     fdt_size_dt_strings(fdt) +
		     5 * sizeof(struct fdt_reserve_entry) +
		     EFI_AURORA_FDT_ROOM + off,
		     EFI_PAGE_SIZE) - off;

	if (want > alloc_size ||
	    fdt_shrink_to_minimum(fdt, EFI_AURORA_FDT_ROOM) < 0)
		log_warning("aurora: no room for the boot record\n");
}

/*
 * Write what is not in this device tree yet. Called when an image is loaded,
 * when efi_install_fdt() installs a copy for the OS, and when EFI_DT_FIXUP
 * processes or installs a replacement tree.
 */
void efi_aurora_flush(void *fdt)
{
	int matched, ret;

	if (!fdt || fdt_check_header(fdt))
		return;
	ret = copy_aura_record(fdt);
	if (ret) {
		log_warning("aurora: could not copy prior boot record (%d)\n",
			    ret);
		return;
	}
	matched = count_flushed(fdt);
	while (matched < pending_cnt) {
		ret = add_one(fdt, &pending[matched]);
		if (ret) {
			log_warning("aurora: no room for EFI image record %d (%d)\n",
				    matched, ret);
			return;
		}
		matched++;
	}
}

void efi_aurora_measure(const void *efi, size_t efi_size, bool authenticated)
{
	struct aurora_measurement *m;

	if (pending_cnt >= AURORA_MAX_IMAGES) {
		log_warning("aurora: EFI image record full\n");
		return;
	}
	m = &pending[pending_cnt++];
	m->enforcing = efi_secure_boot_enabled();
	m->audit = efi_secure_boot_audit();
	m->authenticated = authenticated;
	sha256_csum_wd(efi, efi_size, m->digest, CHUNKSZ_SHA256);
	log_info("aurora: EFI image %d sha256 %02x%02x%02x%02x... %s\n",
		 pending_cnt - 1, m->digest[0], m->digest[1], m->digest[2],
		 m->digest[3], !m->enforcing && !m->audit ? "measured" :
		 authenticated ? "verified" :
		 m->audit ? "NOT verified (audit, started)" : "NOT verified");
	efi_aurora_flush(efi_get_configuration_table(&efi_guid_fdt));
}
