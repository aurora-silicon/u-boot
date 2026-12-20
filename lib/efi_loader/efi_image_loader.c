// SPDX-License-Identifier: GPL-2.0+
/*
 *  EFI image loader
 *
 *  based partly on wine code
 *
 *  Copyright (c) 2016 Alexander Graf
 */

#define LOG_CATEGORY LOGC_EFI

#include <abuf.h>
#include <cpu_func.h>
#include <ctxr_exec_window.h>
#include <efi_loader.h>
#include <gzip.h>
#include <lmb.h>
#include <log.h>
#include <malloc.h>
#include <mapmem.h>
#include <pe.h>
#include <sort.h>
#include <crypto/mscode.h>
#include <crypto/pkcs7_parser.h>
#include <asm/sections.h>
#include <asm/unaligned.h>
#include <linux/err.h>
#include <linux/sizes.h>
#include <linux/zstd.h>

const efi_guid_t efi_global_variable_guid = EFI_GLOBAL_VARIABLE_GUID;
const efi_guid_t efi_guid_device_path = EFI_DEVICE_PATH_PROTOCOL_GUID;
const efi_guid_t efi_guid_loaded_image = EFI_LOADED_IMAGE_PROTOCOL_GUID;
const efi_guid_t efi_guid_loaded_image_device_path =
		EFI_LOADED_IMAGE_DEVICE_PATH_PROTOCOL_GUID;
const efi_guid_t efi_simple_file_system_protocol_guid =
		EFI_SIMPLE_FILE_SYSTEM_PROTOCOL_GUID;
const efi_guid_t efi_file_info_guid = EFI_FILE_INFO_GUID;

static int machines[] = {
#if defined(__aarch64__)
	IMAGE_FILE_MACHINE_ARM64,
#elif defined(__arm__)
	IMAGE_FILE_MACHINE_ARM,
	IMAGE_FILE_MACHINE_THUMB,
	IMAGE_FILE_MACHINE_ARMNT,
#endif

#if defined(__x86_64__)
	IMAGE_FILE_MACHINE_AMD64,
#elif defined(__i386__)
	IMAGE_FILE_MACHINE_I386,
#endif

#if defined(__riscv) && (__riscv_xlen == 32)
	IMAGE_FILE_MACHINE_RISCV32,
#endif

#if defined(__riscv) && (__riscv_xlen == 64)
	IMAGE_FILE_MACHINE_RISCV64,
#endif
	0 };

/**
 * efi_print_image_info() - print information about a loaded image
 *
 * If the program counter is located within the image the offset to the base
 * address is shown.
 *
 * @obj:	EFI object
 * @image:	loaded image
 * @pc:		program counter (use NULL to suppress offset output)
 * Return:	status code
 */
static efi_status_t efi_print_image_info(struct efi_loaded_image_obj *obj,
					 struct efi_loaded_image *image,
					 void *pc)
{
	printf("UEFI image");
	printf(" [0x%p:0x%p]",
	       image->image_base, image->image_base + image->image_size - 1);
	if (pc && pc >= image->image_base &&
	    pc < image->image_base + image->image_size)
		printf(" pc=0x%zx", pc - image->image_base);
	if (image->file_path)
		printf(" '%pD'", image->file_path);
	printf("\n");
	return EFI_SUCCESS;
}

/**
 * efi_print_image_infos() - print information about all loaded images
 *
 * @pc:		program counter (use NULL to suppress offset output)
 */
void efi_print_image_infos(void *pc)
{
	struct efi_object *efiobj;
	struct efi_handler *handler;

	list_for_each_entry(efiobj, &efi_obj_list, link) {
		list_for_each_entry(handler, &efiobj->protocols, link) {
			if (!guidcmp(&handler->guid, &efi_guid_loaded_image)) {
				efi_print_image_info(
					(struct efi_loaded_image_obj *)efiobj,
					handler->protocol_interface, pc);
			}
		}
	}
}

/**
 * efi_loader_relocate() - relocate UEFI binary
 *
 * @rel:		pointer to the relocation table
 * @rel_size:		size of the relocation table in bytes
 * @efi_reloc:		actual load address of the image
 * @pref_address:	preferred load address of the image
 * @virt_size:		virtual image size as provided in the PE-COFF header
 * Return:		status code
 */
static efi_status_t efi_loader_relocate(const IMAGE_BASE_RELOCATION *rel,
					unsigned long rel_size, void *efi_reloc,
					unsigned long pref_address,
					unsigned long virt_size)
{
	unsigned long delta = (unsigned long)efi_reloc - pref_address;
	const IMAGE_BASE_RELOCATION *end;
	int i;

	if (delta == 0)
		return EFI_SUCCESS;

	end = (const IMAGE_BASE_RELOCATION *)((const char *)rel + rel_size);
	while (rel + 1 < end) {
		const uint16_t *relocs = (const uint16_t *)(rel + 1);

		/* Each block must start on a 32-bit boundary */
		if (!IS_ALIGNED((uintptr_t)rel, sizeof(uint32_t))) {
			log_debug("Relocation block not 32-bit aligned\n");
			return EFI_LOAD_ERROR;
		}
		/* Relocation block cannot be shorter than its header */
		if (rel->SizeOfBlock < sizeof(*rel)) {
			log_debug("Relocation block too small: %u\n",
				rel->SizeOfBlock);
			return EFI_LOAD_ERROR;
		}
		/* All relocation entries must be inside the .reloc section */
		if ((const char *)rel + rel->SizeOfBlock > (const char *)end) {
			log_debug("Relocation block exceeds relocation data\n");
			return EFI_LOAD_ERROR;
		}
		/*
		 * Relocations must be within the virtual address range.
		 * This also ensures that there is no overflow in the
		 * entry_offset check below.
		 */
		if (rel->VirtualAddress > virt_size) {
			log_debug("relocation address out of bounds\n");
			return EFI_LOAD_ERROR;
		}

		i = (rel->SizeOfBlock - sizeof(*rel)) / sizeof(uint16_t);
		while (i--) {
			uint32_t entry_offset = *relocs & 0xfff;
			unsigned long offset;
			int type = *relocs >> EFI_PAGE_SHIFT;
			uint64_t *x64;
			uint32_t *x32;
			uint16_t *x16;

			/*
			 * Relocation address must be within virtual address
			 * range.
			 */
			if (entry_offset > virt_size - rel->VirtualAddress) {
				log_debug("relocation address out of bounds\n");
				return EFI_LOAD_ERROR;
			}

			offset = rel->VirtualAddress + entry_offset;
			x64 = efi_reloc + offset;
			x32 = efi_reloc + offset;
			x16 = efi_reloc + offset;

			switch (type) {
			case IMAGE_REL_BASED_ABSOLUTE:
				break;
			case IMAGE_REL_BASED_HIGH:
				if (sizeof(uint16_t) > virt_size - offset) {
					log_debug("relocation address out of bounds\n");
					return EFI_LOAD_ERROR;
				}
				*x16 += ((uint32_t)delta) >> 16;
				break;
			case IMAGE_REL_BASED_LOW:
				if (sizeof(uint16_t) > virt_size - offset) {
					log_debug("relocation address out of bounds\n");
					return EFI_LOAD_ERROR;
				}
				*x16 += (uint16_t)delta;
				break;
			case IMAGE_REL_BASED_HIGHLOW:
				if (sizeof(uint32_t) > virt_size - offset) {
					log_debug("relocation address out of bounds\n");
					return EFI_LOAD_ERROR;
				}
				*x32 += (uint32_t)delta;
				break;
			case IMAGE_REL_BASED_DIR64:
				if (sizeof(uint64_t) > virt_size - offset) {
					log_debug("relocation address out of bounds\n");
					return EFI_LOAD_ERROR;
				}
				*x64 += (uint64_t)delta;
				break;
#ifdef __riscv
			case IMAGE_REL_BASED_RISCV_HI20:
				if (sizeof(uint32_t) > virt_size - offset) {
					log_debug("relocation address out of bounds\n");
					return EFI_LOAD_ERROR;
				}
				*x32 = ((*x32 & 0xfffff000) + (uint32_t)delta) |
					(*x32 & 0x00000fff);
				break;
			case IMAGE_REL_BASED_RISCV_LOW12I:
			case IMAGE_REL_BASED_RISCV_LOW12S:
				/* We know that we're 4k aligned */
				if (delta & 0xfff) {
					log_err("Unsupported reloc offset\n");
					return EFI_LOAD_ERROR;
				}
				break;
#endif
			default:
				log_err("Unknown Relocation off %lx type %x\n",
					offset, type);
				return EFI_LOAD_ERROR;
			}
			relocs++;
		}
		rel = (const IMAGE_BASE_RELOCATION *)relocs;
	}
	return EFI_SUCCESS;
}

/**
 * efi_set_code_and_data_type() - determine the memory types to be used for code
 *				  and data.
 *
 * @loaded_image_info:	image descriptor
 * @image_type:		field Subsystem of the optional header for
 *			Windows specific field
 */
static void efi_set_code_and_data_type(
			struct efi_loaded_image *loaded_image_info,
			uint16_t image_type)
{
	switch (image_type) {
	case IMAGE_SUBSYSTEM_EFI_APPLICATION:
		loaded_image_info->image_code_type = EFI_LOADER_CODE;
		loaded_image_info->image_data_type = EFI_LOADER_DATA;
		break;
	case IMAGE_SUBSYSTEM_EFI_BOOT_SERVICE_DRIVER:
		loaded_image_info->image_code_type = EFI_BOOT_SERVICES_CODE;
		loaded_image_info->image_data_type = EFI_BOOT_SERVICES_DATA;
		break;
	case IMAGE_SUBSYSTEM_EFI_RUNTIME_DRIVER:
	case IMAGE_SUBSYSTEM_EFI_ROM:
		loaded_image_info->image_code_type = EFI_RUNTIME_SERVICES_CODE;
		loaded_image_info->image_data_type = EFI_RUNTIME_SERVICES_DATA;
		break;
	default:
		log_err("invalid image type: %u\n", image_type);
		/* Let's assume it is an application */
		loaded_image_info->image_code_type = EFI_LOADER_CODE;
		loaded_image_info->image_data_type = EFI_LOADER_DATA;
		break;
	}
}

/**
 * efi_image_region_add() - add an entry of region
 * @regs:	Pointer to array of regions
 * @start:	Start address of region (included)
 * @end:	End address of region (excluded)
 * @nocheck:	flag against overlapped regions
 *
 * Take one entry of region \[@start, @end\[ and insert it into the list.
 *
 * * If @nocheck is false, the list will be sorted ascending by address.
 *   Overlapping entries will not be allowed.
 *
 * * If @nocheck is true, the list will be sorted ascending by sequence
 *   of adding the entries. Overlapping is allowed.
 *
 * Return:	status code
 */
efi_status_t efi_image_region_add(struct efi_image_regions *regs,
				  const void *start, const void *end,
				  int nocheck)
{
	struct image_region *reg;
	int i, j;

	if (regs->num >= regs->max) {
		log_err("%s: no more room for regions\n", __func__);
		return EFI_OUT_OF_RESOURCES;
	}

	if (end < start)
		return EFI_INVALID_PARAMETER;

	for (i = 0; i < regs->num; i++) {
		reg = &regs->reg[i];
		if (nocheck)
			continue;

		/* new data after registered region */
		if (start >= reg->data + reg->size)
			continue;

		/* new data preceding registered region */
		if (end <= reg->data) {
			for (j = regs->num - 1; j >= i; j--)
				memcpy(&regs->reg[j + 1], &regs->reg[j],
				       sizeof(*reg));
			break;
		}

		/* new data overlapping registered region */
		log_err("%s: new region already part of another\n", __func__);
		return EFI_INVALID_PARAMETER;
	}

	reg = &regs->reg[i];
	reg->data = start;
	reg->size = end - start;
	regs->num++;

	return EFI_SUCCESS;
}

/**
 * cmp_pe_section() - compare virtual addresses of two PE image sections
 * @arg1:	pointer to pointer to first section header
 * @arg2:	pointer to pointer to second section header
 *
 * Compare the virtual addresses of two sections of an portable executable.
 * The arguments are defined as const void * to allow usage with qsort().
 *
 * Return:	-1 if the virtual address of arg1 is less than that of arg2,
 *		0 if the virtual addresses are equal, 1 if the virtual address
 *		of arg1 is greater than that of arg2.
 */
static int cmp_pe_section(const void *arg1, const void *arg2)
{
	const IMAGE_SECTION_HEADER *section1, *section2;

	section1 = *((const IMAGE_SECTION_HEADER **)arg1);
	section2 = *((const IMAGE_SECTION_HEADER **)arg2);

	if (section1->VirtualAddress < section2->VirtualAddress)
		return -1;
	else if (section1->VirtualAddress == section2->VirtualAddress)
		return 0;
	else
		return 1;
}

/**
 * efi_prepare_aligned_image() - prepare 8-byte aligned image
 * @efi:		pointer to the EFI binary
 * @efi_size:		size of @efi binary
 *
 * If @efi is not 8-byte aligned, this function newly allocates
 * the image buffer.
 *
 * Return:	valid pointer to a image, return NULL if allocation fails.
 */
void *efi_prepare_aligned_image(void *efi, u64 *efi_size)
{
	size_t new_efi_size;
	void *new_efi;

	/*
	 * Size must be 8-byte aligned and the trailing bytes must be
	 * zero'ed. Otherwise hash value may be incorrect.
	 */
	if (!IS_ALIGNED(*efi_size, 8)) {
		new_efi_size = ALIGN(*efi_size, 8);
		new_efi = calloc(new_efi_size, 1);
		if (!new_efi)
			return NULL;
		memcpy(new_efi, efi, *efi_size);
		*efi_size = new_efi_size;
		return new_efi;
	} else {
		return efi;
	}
}

/**
 * efi_image_parse() - parse a PE image
 * @efi:	Pointer to image
 * @len:	Size of @efi
 * @regp:	Pointer to a list of regions
 * @auth:	Pointer to a pointer to authentication data in PE
 * @auth_len:	Size of @auth
 *
 * Parse image binary in PE32(+) format, assuming that sanity of PE image
 * has been checked by a caller.
 * On success, an address of authentication data in @efi and its size will
 * be returned in @auth and @auth_len, respectively.
 *
 * Return:	true on success, false on error
 */
bool efi_image_parse(void *efi, size_t len, struct efi_image_regions **regp,
		     WIN_CERTIFICATE **auth, size_t *auth_len)
{
	struct efi_image_regions *regs;
	IMAGE_DOS_HEADER *dos;
	IMAGE_NT_HEADERS32 *nt;
	IMAGE_SECTION_HEADER *sections, **sorted;
	int num_regions, num_sections, i;
	int ctidx = IMAGE_DIRECTORY_ENTRY_SECURITY;
	u32 align, size, authsz, authoff;
	size_t bytes_hashed;

	dos = (void *)efi;
	nt = (void *)(efi + dos->e_lfanew);
	authoff = 0;
	authsz = 0;

	/*
	 * Count maximum number of regions to be digested.
	 * We don't have to have an exact number here.
	 * See efi_image_region_add()'s in parsing below.
	 */
	num_regions = 3; /* for header */
	num_regions += nt->FileHeader.NumberOfSections;
	num_regions++; /* for extra */

	regs = calloc(sizeof(*regs) + sizeof(struct image_region) * num_regions,
		      1);
	if (!regs)
		goto err;
	regs->max = num_regions;

	/*
	 * Collect data regions for hash calculation
	 * 1. File headers
	 */
	if (nt->OptionalHeader.Magic == IMAGE_NT_OPTIONAL_HDR64_MAGIC) {
		IMAGE_NT_HEADERS64 *nt64 = (void *)nt;
		IMAGE_OPTIONAL_HEADER64 *opt = &nt64->OptionalHeader;

		/* Skip CheckSum */
		efi_image_region_add(regs, efi, &opt->CheckSum, 0);
		if (nt64->OptionalHeader.NumberOfRvaAndSizes <= ctidx) {
			efi_image_region_add(regs,
					     &opt->Subsystem,
					     efi + opt->SizeOfHeaders, 0);
		} else {
			/* Skip Certificates Table */
			efi_image_region_add(regs,
					     &opt->Subsystem,
					     &opt->DataDirectory[ctidx], 0);
			efi_image_region_add(regs,
					     &opt->DataDirectory[ctidx] + 1,
					     efi + opt->SizeOfHeaders, 0);

			authoff = opt->DataDirectory[ctidx].VirtualAddress;
			authsz = opt->DataDirectory[ctidx].Size;
		}

		bytes_hashed = opt->SizeOfHeaders;
		align = opt->FileAlignment;
	} else if (nt->OptionalHeader.Magic == IMAGE_NT_OPTIONAL_HDR32_MAGIC) {
		IMAGE_OPTIONAL_HEADER32 *opt = &nt->OptionalHeader;

		/* Skip CheckSum */
		efi_image_region_add(regs, efi, &opt->CheckSum, 0);
		if (nt->OptionalHeader.NumberOfRvaAndSizes <= ctidx) {
			efi_image_region_add(regs,
					     &opt->Subsystem,
					     efi + opt->SizeOfHeaders, 0);
		} else {
			/* Skip Certificates Table */
			efi_image_region_add(regs, &opt->Subsystem,
					     &opt->DataDirectory[ctidx], 0);
			efi_image_region_add(regs,
					     &opt->DataDirectory[ctidx] + 1,
					     efi + opt->SizeOfHeaders, 0);

			authoff = opt->DataDirectory[ctidx].VirtualAddress;
			authsz = opt->DataDirectory[ctidx].Size;
		}

		bytes_hashed = opt->SizeOfHeaders;
		align = opt->FileAlignment;
	} else {
		log_err("%s: Invalid optional header magic %x\n", __func__,
			nt->OptionalHeader.Magic);
		goto err;
	}

	/* 2. Sections */
	num_sections = nt->FileHeader.NumberOfSections;
	sections = (void *)((uint8_t *)&nt->OptionalHeader +
			    nt->FileHeader.SizeOfOptionalHeader);
	sorted = calloc(sizeof(IMAGE_SECTION_HEADER *), num_sections);
	if (!sorted) {
		log_err("%s: Out of memory\n", __func__);
		goto err;
	}

	/*
	 * Make sure the section list is in ascending order.
	 */
	for (i = 0; i < num_sections; i++)
		sorted[i] = &sections[i];
	qsort(sorted, num_sections, sizeof(sorted[0]), cmp_pe_section);

	for (i = 0; i < num_sections; i++) {
		if (!sorted[i]->SizeOfRawData)
			continue;

		size = (sorted[i]->SizeOfRawData + align - 1) & ~(align - 1);
		efi_image_region_add(regs, efi + sorted[i]->PointerToRawData,
				     efi + sorted[i]->PointerToRawData + size,
				     0);
		log_debug("section[%d](%s): raw: 0x%x-0x%x, virt: %x-%x\n",
			  i, sorted[i]->Name,
			  sorted[i]->PointerToRawData,
			  sorted[i]->PointerToRawData + size,
			  sorted[i]->VirtualAddress,
			  sorted[i]->VirtualAddress
			    + sorted[i]->Misc.VirtualSize);

		bytes_hashed += size;
	}
	free(sorted);

	/* 3. Extra data excluding Certificates Table */
	if (bytes_hashed + authsz < len) {
		log_debug("extra data for hash: %zu\n",
			  len - (bytes_hashed + authsz));
		efi_image_region_add(regs, efi + bytes_hashed,
				     efi + len - authsz, 0);
	}

	/* Return Certificates Table */
	if (authsz) {
		if (len < authoff + authsz) {
			log_err("%s: Size for auth too large: %u >= %zu\n",
				__func__, authsz, len - authoff);
			goto err;
		}
		if (authsz < sizeof(*auth)) {
			log_err("%s: Size for auth too small: %u < %zu\n",
				__func__, authsz, sizeof(*auth));
			goto err;
		}
		*auth = efi + authoff;
		*auth_len = authsz;
		log_debug("WIN_CERTIFICATE: 0x%x, size: 0x%x\n", authoff,
			  authsz);
	} else {
		*auth = NULL;
		*auth_len = 0;
	}

	*regp = regs;

	return true;

err:
	free(regs);

	return false;
}

#ifdef CONFIG_EFI_SECURE_BOOT
/**
 * efi_image_verify_digest - verify image's message digest
 * @regs:	Array of memory regions to digest
 * @msg:	Signature in pkcs7 structure
 *
 * @regs contains all the data in a PE image to digest. Calculate
 * a hash value based on @regs and compare it with a messaged digest
 * in the content (SpcPeImageData) of @msg's contentInfo.
 *
 * Return:	true if verified, false if not
 */
static bool efi_image_verify_digest(struct efi_image_regions *regs,
				    struct pkcs7_message *msg)
{
	struct pefile_context ctx;
	void *hash;
	int hash_len, ret;

	const void *data;
	size_t data_len;
	size_t asn1hdrlen;

	/* get pkcs7's contentInfo */
	ret = pkcs7_get_content_data(msg, &data, &data_len, &asn1hdrlen);
	if (ret < 0 || !data)
		return false;

	/* parse data and retrieve a message digest into ctx */
	ret = mscode_parse(&ctx, data, data_len, asn1hdrlen);
	if (ret < 0)
		return false;

	/* calculate a hash value of PE image */
	hash = NULL;
	if (!efi_hash_regions(regs->reg, regs->num, &hash, ctx.digest_algo,
			      &hash_len))
		return false;

	/* match the digest */
	if (ctx.digest_len != hash_len || memcmp(ctx.digest, hash, hash_len))
		return false;

	return true;
}

/**
 * efi_image_authenticate() - verify a signature of signed image
 * @efi:	Pointer to image
 * @efi_size:	Size of @efi
 *
 * A signed image should have its signature stored in a table of its PE header.
 * So if an image is signed and only if if its signature is verified using
 * signature databases, an image is authenticated.
 * If an image is not signed, its validity is checked by using
 * efi_image_unsigned_authenticated().
 * TODO:
 * When AuditMode==0, if the image's signature is not found in
 * the authorized database, or is found in the forbidden database,
 * the image will not be started and instead, information about it
 * will be placed in this table.
 * When AuditMode==1, an EFI_IMAGE_EXECUTION_INFO element is created
 * in the EFI_IMAGE_EXECUTION_INFO_TABLE for every certificate found
 * in the certificate table of every image that is validated.
 *
 * Return:	true if authenticated, false if not
 */
static bool efi_image_authenticate(void *efi, size_t efi_size)
{
	struct efi_image_regions *regs = NULL;
	WIN_CERTIFICATE *wincerts = NULL, *wincert;
	size_t wincerts_len;
	struct pkcs7_message *msg = NULL;
	struct efi_signature_store *db = NULL, *dbx = NULL;
	struct efi_sig_data *match = NULL, *authority = NULL;
	void *new_efi = NULL;
	u8 *auth, *wincerts_end;
	u64 new_efi_size = efi_size;
	size_t auth_size;
	bool ret = false;

	log_debug("%s: Enter, %d\n", __func__, ret);

	if (!efi_secure_boot_enabled() && !efi_secure_boot_audit())
		return true;

	new_efi = efi_prepare_aligned_image(efi, &new_efi_size);
	if (!new_efi)
		return false;

	if (!efi_image_parse(new_efi, new_efi_size, &regs, &wincerts,
			     &wincerts_len)) {
		log_err("Parsing PE executable image failed\n");
		goto out;
	}

	/*
	 * verify signature using db and dbx
	 */
	db = efi_sigstore_parse_sigdb(u"db");
	if (!db) {
		log_err("Getting signature database(db) failed\n");
		goto out;
	}

	dbx = efi_sigstore_parse_sigdb(u"dbx");
	if (!dbx) {
		log_err("Getting signature database(dbx) failed\n");
		goto out;
	}

	if (efi_signature_lookup_digest(regs, dbx, true)) {
		log_debug("Image's digest was found in \"dbx\"\n");
		goto out;
	}

	/*
	 * go through WIN_CERTIFICATE list
	 * NOTE:
	 * We may have multiple signatures either as WIN_CERTIFICATE's
	 * in PE header, or as pkcs7 SignerInfo's in SignedData.
	 * So the verification policy here is:
	 *   - Success if, at least, one of signatures is verified
	 *   - unless signature is rejected explicitly with its digest.
	 */

	for (wincert = wincerts, wincerts_end = (u8 *)wincerts + wincerts_len;
	     (u8 *)wincert < wincerts_end;
	     wincert = (WIN_CERTIFICATE *)
			((u8 *)wincert + ALIGN(wincert->dwLength, 8))) {
		if ((u8 *)wincert + sizeof(*wincert) >= wincerts_end)
			break;

		if (wincert->dwLength <= sizeof(*wincert)) {
			log_debug("dwLength too small: %u < %zu\n",
				  wincert->dwLength, sizeof(*wincert));
			continue;
		}

		log_debug("WIN_CERTIFICATE_TYPE: 0x%x\n",
			  wincert->wCertificateType);

		auth = (u8 *)wincert + sizeof(*wincert);
		auth_size = wincert->dwLength - sizeof(*wincert);
		if (wincert->wCertificateType == WIN_CERT_TYPE_EFI_GUID) {
			if (auth + sizeof(efi_guid_t) >= wincerts_end)
				break;

			if (auth_size <= sizeof(efi_guid_t)) {
				log_debug("dwLength too small: %u < %zu\n",
					  wincert->dwLength, sizeof(*wincert));
				continue;
			}
			if (guidcmp(auth, &efi_guid_cert_type_pkcs7)) {
				log_debug("Certificate type not supported: %pUs\n",
					  auth);
				ret = false;
				goto out;
			}

			auth += sizeof(efi_guid_t);
			auth_size -= sizeof(efi_guid_t);
		} else if (wincert->wCertificateType
				!= WIN_CERT_TYPE_PKCS_SIGNED_DATA) {
			log_debug("Certificate type not supported\n");
			ret = false;
			goto out;
		}

		msg = pkcs7_parse_message(auth, auth_size);
		if (IS_ERR(msg)) {
			log_err("Parsing image's signature failed\n");
			msg = NULL;
			continue;
		}

		/*
		 * verify signatures in pkcs7's signedInfos which are
		 * to authenticate the integrity of pkcs7's contentInfo.
		 *
		 * NOTE:
		 * UEFI specification defines two signature types possible
		 * in signature database:
		 * a. x509 certificate, where a signature in image is
		 *    a message digest encrypted by RSA public key
		 *    (EFI_CERT_X509_GUID)
		 * b. bare hash value of message digest
		 *    (EFI_CERT_SHAxxx_GUID)
		 *
		 * efi_signature_verify() handles case (a), while
		 * efi_signature_lookup_digest() handles case (b).
		 *
		 * There is a third type:
		 * c. message digest of a certificate
		 *    (EFI_CERT_X509_SHAAxxx_GUID)
		 * This type of signature is used only in revocation list
		 * (dbx) and handled as part of efi_signatgure_verify().
		 */
		/* try black-list first */
		if (efi_signature_verify_one(regs, msg, dbx)) {
			ret = false;
			log_debug("Signature was rejected by \"dbx\"\n");
			goto out;
		}

		if (!efi_signature_check_signers(msg, dbx)) {
			ret = false;
			log_debug("Signer(s) in \"dbx\"\n");
			goto out;
		}

		/* try white-list */
		match = NULL;
		if (!efi_signature_verify_auth(regs, msg, db, dbx, &match)) {
			log_debug("Signature was not verified by \"db\"\n");
			continue;
		}

		/*
		 * now calculate an image's hash value and compare it with
		 * a messaged digest embedded in pkcs7's contentInfo
		 */
		if (efi_image_verify_digest(regs, msg)) {
			/* the first db entry that authorised the image */
			if (!ret)
				authority = match;
			ret = true;
			continue;
		}

		log_debug("Message digest doesn't match\n");
	}

	/* last resort try the image sha256 hash in db */
	if (!ret && efi_signature_lookup_digest_auth(regs, db, false, &match)) {
		authority = match;
		ret = true;
	}

	/*
	 * TCG PC Client PFP: record which db entry authorised this image
	 * (EV_EFI_VARIABLE_AUTHORITY in PCR 7), before db is freed.
	 */
	if (ret && authority && efi_secure_boot_enabled() &&
	    IS_ENABLED(CONFIG_EFI_TCG2_PROTOCOL) &&
	    tcg2_measure_image_authority(&authority->owner, authority->data,
					 authority->size) != EFI_SUCCESS) {
		log_err("Measuring the image authority failed\n");
		ret = false;
	}

out:
	efi_sigstore_free(db);
	efi_sigstore_free(dbx);
	pkcs7_free_message(msg);
	free(regs);
	if (new_efi != efi)
		free(new_efi);

	log_debug("%s: Exit, %d\n", __func__, ret);
	return ret;
}
#else
static bool efi_image_authenticate(void *efi, size_t efi_size)
{
	return true;
}
#endif /* CONFIG_EFI_SECURE_BOOT */

/**
 * efi_check_pe() - check if a memory buffer contains a PE-COFF image
 *
 * @buffer:	buffer to check
 * @size:	size of buffer
 * @nt_header:	on return pointer to NT header of PE-COFF image
 * Return:	EFI_SUCCESS if the buffer contains a PE-COFF image
 */
efi_status_t efi_check_pe(void *buffer, size_t size, void **nt_header)
{
	IMAGE_DOS_HEADER *dos = buffer;
	IMAGE_NT_HEADERS32 *nt;

	if (size < sizeof(*dos))
		return EFI_INVALID_PARAMETER;

	/* Check for DOS magix */
	if (dos->e_magic != IMAGE_DOS_SIGNATURE)
		return EFI_INVALID_PARAMETER;

	/*
	 * Check if the image section header fits into the file. Knowing that at
	 * least one section header follows we only need to check for the length
	 * of the 64bit header which is longer than the 32bit header.
	 */
	if (size < dos->e_lfanew + sizeof(IMAGE_NT_HEADERS32))
		return EFI_INVALID_PARAMETER;
	nt = (IMAGE_NT_HEADERS32 *)((u8 *)buffer + dos->e_lfanew);

	/* Check for PE-COFF magic */
	if (nt->Signature != IMAGE_NT_SIGNATURE)
		return EFI_INVALID_PARAMETER;

	if (nt_header)
		*nt_header = nt;

	return EFI_SUCCESS;
}

/**
 * section_size() - determine size of section
 *
 * The size of a section in memory if normally given by VirtualSize.
 * If VirtualSize is not provided, use SizeOfRawData.
 *
 * @sec:	section header
 * Return:	size of section in memory
 */
static u32 section_size(IMAGE_SECTION_HEADER *sec)
{
	if (sec->Misc.VirtualSize)
		return sec->Misc.VirtualSize;
	else
		return sec->SizeOfRawData;
}

/*
 * The start of a Linux kernel PE file, which overlays the MS-DOS header. An
 * arm64 Image is laid out as Documentation/arch/arm64/booting.rst describes. A
 * zboot image is a small decompressor with the kernel as its payload.
 */
struct linux_efi_header {
	__le32 code0;
	__le32 zboot_type;
	__le64 text_offset;
	__le64 image_size;
	__le64 flags;
	__le64 res[3];
	__le32 magic;
	__le32 pe_offset;
};

#define LINUX_ARM64_IMAGE_MAGIC	0x644d5241	/* "ARM\x64" */
#define LINUX_PE_MAGIC		0x818223cd
#define LINUX_ZBOOT_TYPE	0x676d697a	/* "zimg" */

/*
 * LINUX_EFI_LOADED_IMAGE_FIXED_GUID: the kernel's EFI stub takes this protocol
 * on its image handle to mean that it must run where the loader put it.
 */
static const efi_guid_t efi_guid_linux_image_fixed =
	EFI_GUID(0xf5a37b6d, 0x3344, 0x42a5,
		 0xb6, 0xbb, 0x97, 0x86, 0x48, 0xc1, 0x89, 0x0a);

static bool efi_linux_is_zboot(const struct linux_efi_header *hdr)
{
	return le32_to_cpu(hdr->magic) == LINUX_PE_MAGIC &&
	       le32_to_cpu(hdr->zboot_type) == LINUX_ZBOOT_TYPE;
}

/*
 * The rest of a zboot header, after code0 and zboot_type: where the compressed
 * kernel is in the file and how it was compressed. The size of the kernel it
 * holds is a 32-bit little-endian value at the end of the compressed data. In
 * gzip that is part of the format and counted in payload_size. For the other
 * methods it is appended after payload_size bytes.
 */
struct linux_zboot_header {
	__le32 code0;
	__le32 zboot_type;
	__le32 payload_offset;
	__le32 payload_size;
	__le32 reserved[2];
	char comp_type[32];
};

/**
 * efi_unpack_zboot_for_ctxr() - decompress a zboot kernel the window must hold
 *
 * A zboot image decompresses its kernel itself, into memory it picks from the
 * memory map, which is outside the CTXR window, and then starts it in place.
 * When a window is in use, decompress the kernel here instead, so that the
 * arm64 Image it holds is loaded like any other Image: in the window, run in
 * place by the EFI stub. The kernel is the zboot image's payload.
 *
 * Only an authenticated image is decompressed: one that failed Secure Boot is
 * refused when it is started, so its header and compressed stream are never
 * parsed. It is loaded as it is, like an image with no window.
 *
 * Only gzip and zstd, the methods of an arm64 zboot image that U-Boot has
 * decompressors for, are handled. For any other method, or an image
 * that doesn't decompress to an arm64 Image, *@image is left NULL and the
 * zboot image is loaded as it is.
 *
 * @efi:		the PE file
 * @efi_size:		size of @efi in bytes
 * @authenticated:	the image passed Secure Boot (or audit mode lets it run)
 * @image:		set to the decompressed kernel, to be freed with
 *			efi_free_pages(), or NULL
 * @image_size:		set to the size of *@image in bytes
 */
static void efi_unpack_zboot_for_ctxr(void *efi, size_t efi_size,
				      bool authenticated, void **image,
				      size_t *image_size)
{
	const struct linux_zboot_header *zh = efi;
	struct ctxr_exec_window win;
	u32 off, len, size;
	u64 buf;
	bool zstd;
	int ret;

	*image = NULL;
	*image_size = 0;

	if (!authenticated || efi_size < sizeof(struct linux_efi_header) ||
	    !efi_linux_is_zboot(efi) || !ctxr_exec_window_get(&win))
		return;

	/* Older kernels name it "zstd22" */
	zstd = !strncmp(zh->comp_type, "zstd", sizeof(zh->comp_type)) ||
	       !strncmp(zh->comp_type, "zstd22", sizeof(zh->comp_type));
	if (!(zstd && IS_ENABLED(CONFIG_ZSTD)) &&
	    !(!strncmp(zh->comp_type, "gzip", sizeof(zh->comp_type)) &&
	      IS_ENABLED(CONFIG_GZIP))) {
		log_warning("zboot: can't decompress '%.*s' here\n",
			    (int)sizeof(zh->comp_type), zh->comp_type);
		return;
	}

	off = le32_to_cpu(zh->payload_offset);
	len = le32_to_cpu(zh->payload_size);
	if (off > efi_size || len > efi_size - off || len < 4 ||
	    (zstd && efi_size - off - len < 4)) {
		log_err("zboot: payload [%#x, +%#x) is not in the file\n", off,
			len);
		return;
	}
	size = get_unaligned_le32(efi + off + len - (zstd ? 0 : 4));
	if (size < sizeof(struct linux_efi_header)) {
		log_err("zboot: bad kernel size %#x\n", size);
		return;
	}

	if (efi_allocate_pages(EFI_ALLOCATE_ANY_PAGES, EFI_BOOT_SERVICES_DATA,
			       efi_size_in_pages(size), &buf) != EFI_SUCCESS) {
		log_err("zboot: no memory for the %#x byte kernel\n", size);
		return;
	}

	if (IS_ENABLED(CONFIG_ZSTD) && zstd) {
		struct abuf in, out;

		abuf_init_set(&in, efi + off, len);
		abuf_init_set(&out, (void *)(uintptr_t)buf, size);
		ret = zstd_decompress(&in, &out);
		ret = ret == size ? 0 : -EINVAL;
	} else if (IS_ENABLED(CONFIG_GZIP)) {
		unsigned long src_len = len;

		ret = gunzip((void *)(uintptr_t)buf, size, efi + off, &src_len);
	} else {
		ret = -ENOSYS;
	}

	if (ret || le32_to_cpu(((struct linux_efi_header *)(uintptr_t)buf)->magic) !=
		   LINUX_ARM64_IMAGE_MAGIC) {
		log_err("zboot: the payload is not an arm64 Image\n");
		efi_free_pages(buf, efi_size_in_pages(size));
		return;
	}

	log_info("zboot: %#x byte kernel decompressed for the CTXR window\n",
		 size);
	*image = (void *)(uintptr_t)buf;
	*image_size = size;
}

/* Confined cores cannot run runtime code outside the window */
static void efi_warn_runtime_outside(const struct ctxr_exec_window *win)
{
	ulong start = ALIGN_DOWN((uintptr_t)__efi_runtime_start, SZ_64K);
	ulong end = ALIGN((uintptr_t)__efi_runtime_stop, SZ_64K);

	if (start < win->base || end > win->base + win->size)
		log_warning("CTXR exec window [%#llx, %#llx): U-Boot's runtime code is outside it, so Linux turns EFI runtime services off\n",
			    win->base, win->base + win->size);
}

/**
 * efi_alloc_in_ctxr_window() - allocate 2 MiB aligned pages inside the window
 *
 * @win:		window to allocate from
 * @size:		size of the allocation in bytes
 * @memory_type:	usage type of the allocated memory
 * Return:		the lowest free address that fits, or NULL if none does
 */
static void *efi_alloc_in_ctxr_window(const struct ctxr_exec_window *win,
				      u64 size, int memory_type)
{
	u64 addr;

	/* A booti that left its image in the window didn't start */
	ctxr_exec_unplace_booti();

	/* Larger than the window, the end of the image would wrap */
	if (size > win->size)
		return NULL;
	size = ALIGN(size, EFI_PAGE_SIZE);

	for (addr = ALIGN(win->base, SZ_2M);
	     addr + size <= win->base + win->size; addr += SZ_2M) {
		u64 alloc = addr;

		if (lmb_release_ctxr_window(addr, size))
			continue;

		if (efi_allocate_pages(EFI_ALLOCATE_ADDRESS, memory_type,
				       size >> EFI_PAGE_SHIFT,
				       &alloc) == EFI_SUCCESS)
			return (void *)(uintptr_t)alloc;

		lmb_hold_ctxr_window(addr, size);
	}

	return NULL;
}

/* GRUB's in-memory module section starts with GRUB_MODULE_MAGIC ("mimg"). */
#define GRUB_MODULE_MAGIC	0x676d696d

/*
 * GRUB may enter the arm64 EFI stub directly. In that case LoadImage
 * never sees the Image and the loaded image handle still describes GRUB.
 * Recognise the stub's aligned allocation (libstub/alignedmem.c): a
 * 64 KiB multiple plus one alignment unit minus one EFI page, below
 * the arm64 EFI allocation limit. Both 64 KiB and 2 MiB alignments give
 * the same residue. Do not divert arbitrary loader code, e.g. the
 * whole UKI that shim allocates before its kernel is loaded.
 */
static bool efi_grub_kernel_alloc(int type, u64 size, const u64 *memory)
{
	return type == EFI_ALLOCATE_MAX_ADDRESS &&
	       *memory == GENMASK_ULL(47, 0) && size >= SZ_64K &&
	       (size & (SZ_64K - 1)) == SZ_64K - EFI_PAGE_SIZE;
}

/**
 * efi_ctxr_kernel_loader() - identify a loader placing a kernel itself
 *
 * @handle:	current image handle
 * @grub_alloc:	whether the request matches an arm64 EFI stub allocation
 * @kernel:	set to the UKI kernel header, or NULL for GRUB
 * Return:	true for a UKI payload or a matching GRUB allocation
 */
static bool efi_ctxr_kernel_loader(efi_handle_t handle, bool grub_alloc,
				    const struct linux_efi_header **kernel)
{
	struct efi_loaded_image *info;
	IMAGE_SECTION_HEADER *sec;
	struct efi_handler *h;
	IMAGE_NT_HEADERS32 *nt;
	bool grub = false;
	int i, n;

	*kernel = NULL;
	if (!handle ||
	    efi_search_protocol(handle, &efi_guid_loaded_image, &h) != EFI_SUCCESS)
		return false;
	info = h->protocol_interface;
	if (!info || !info->image_base ||
	    efi_check_pe(info->image_base, info->image_size,
			 (void **)&nt) != EFI_SUCCESS)
		return false;

	n = nt->FileHeader.NumberOfSections;
	sec = (void *)&nt->OptionalHeader + nt->FileHeader.SizeOfOptionalHeader;
	if ((void *)(sec + n) > info->image_base + info->image_size)
		return false;

	for (i = 0; i < n; i++) {
		u32 off = sec[i].VirtualAddress;

		if (grub_alloc && nt->FileHeader.Machine == IMAGE_FILE_MACHINE_ARM64 &&
		    !memcmp(sec[i].Name, "mods", sizeof("mods")) &&
		    section_size(&sec[i]) >= sizeof(u32) && off <= info->image_size &&
		    info->image_size - off >= sizeof(u32) &&
		    get_unaligned_le32(info->image_base + off) == GRUB_MODULE_MAGIC)
			grub = true;
		if (memcmp(sec[i].Name, ".linux", sizeof(".linux")))
			continue;
		if (section_size(&sec[i]) < sizeof(**kernel) ||
		    off > info->image_size || info->image_size - off < sizeof(**kernel))
			return false;
		*kernel = info->image_base + off;
		return true;
	}

	return grub;
}

/**
 * efi_alloc_kernel_in_ctxr_window() - serve a kernel its loader allocates itself
 *
 * systemd-stub loads the kernel in a UKI into loader code it allocates, and
 * starts it without LoadImage, so efi_load_pe() never sees it. Without an RNG,
 * the EFI stub then runs the kernel where it is. Serve such an allocation from
 * the window for UKIs and for arm64 kernels started directly by GRUB.
 *
 * @caller:		image that asked for the memory
 * @type:		type of allocation to be performed
 * @memory_type:	usage type of the allocated memory
 * @pages:		number of pages to be allocated
 * @memory:		highest address for EFI_ALLOCATE_MAX_ADDRESS, and set to
 *			the allocated memory
 * Return:		EFI_SUCCESS if this allocated it, or EFI_NOT_FOUND
 */
efi_status_t efi_alloc_kernel_in_ctxr_window(efi_handle_t caller, int type,
					     int memory_type, efi_uintn_t pages,
					     u64 *memory)
{
	u64 size = (u64)pages << EFI_PAGE_SHIFT;
	const struct linux_efi_header *hdr;
	struct ctxr_exec_window win;
	void *mem = NULL;

	if (memory_type != EFI_LOADER_CODE || !memory || !pages ||
	    size >> EFI_PAGE_SHIFT != pages ||
	    (type != EFI_ALLOCATE_ANY_PAGES &&
	     type != EFI_ALLOCATE_MAX_ADDRESS) ||
	    !ctxr_exec_window_get(&win))
		return EFI_NOT_FOUND;

	if (!efi_ctxr_kernel_loader(caller, efi_grub_kernel_alloc(type, size, memory),
				    &hdr))
		return EFI_NOT_FOUND;
	/* Its decompressor allocates the kernel itself, wherever it likes */
	if (hdr && efi_linux_is_zboot(hdr)) {
		ctxr_exec_warn_outside(&win, "a UKI's zboot kernel places itself, boot a plain Image");
		return EFI_NOT_FOUND;
	}

	if (type == EFI_ALLOCATE_ANY_PAGES ||
	    *memory >= win.base + win.size - 1)
		mem = efi_alloc_in_ctxr_window(&win, size, memory_type);
	if (!mem) {
		ctxr_exec_warn_outside(&win, "no free 2 MiB aligned range fits the kernel");
		return EFI_NOT_FOUND;
	}

	log_info("CTXR exec window [%#llx, %#llx): %#llx bytes of loader code at %#llx\n",
		 win.base, win.base + win.size, size, (u64)(uintptr_t)mem);
	efi_warn_runtime_outside(&win);
	*memory = (uintptr_t)mem;

	return EFI_SUCCESS;
}

/**
 * efi_place_linux_in_ctxr_window() - keep a kernel inside its executable window
 *
 * A kernel whose image is outside its window keeps its secondary CPUs offline.
 * Load an arm64 Image in the window, at a 2 MiB boundary, and tell the EFI stub
 * to run it in place: that alignment and the protocol take the stub down its
 * path that neither moves the image nor randomises its physical address.
 *
 * efi_load_pe() passes the kernel of a zboot image here once it has
 * decompressed it, see efi_unpack_zboot_for_ctxr(). A zboot image it couldn't
 * decompress can't be placed like this: its decompressor picks the kernel's
 * address from all of the memory map and does not look at the protocol. That,
 * or a window with no room, only gets a warning: the kernel boots on the boot
 * CPU alone. An image that failed Secure Boot is left alone: it never runs.
 *
 * @handle:		loaded image handle
 * @efi:		the PE file, already checked to hold an MS-DOS header
 * @virt_size:		size of the image in memory, from the PE header
 * @memory_type:	usage type of the image's memory
 * @reloc:		set to the image's memory if this placed it
 * @reloc_size:		set to the size of that memory if this placed it
 * Return:		EFI_SUCCESS, or an error installing the protocol. Without
 *			a window, or for any other image, *@reloc is left NULL.
 */
static efi_status_t efi_place_linux_in_ctxr_window(struct efi_loaded_image_obj *handle,
						   const void *efi, u64 virt_size,
						   int memory_type, void **reloc,
						   u64 *reloc_size)
{
	const struct linux_efi_header *hdr = efi;
	struct ctxr_exec_window win;
	efi_status_t ret;
	u64 size;

	*reloc = NULL;

	/* It is refused when it is started: leave it out of the window */
	if (handle->auth_status != EFI_IMAGE_AUTH_PASSED ||
	    !ctxr_exec_window_get(&win))
		return EFI_SUCCESS;

	if (efi_linux_is_zboot(hdr)) {
		ctxr_exec_warn_outside(&win, "a zboot kernel U-Boot can't decompress places itself, boot a plain Image");
		return EFI_SUCCESS;
	}
	if (le32_to_cpu(hdr->magic) != LINUX_ARM64_IMAGE_MAGIC)
		return EFI_SUCCESS;

	size = max(virt_size, le64_to_cpu(hdr->image_size));
	*reloc = efi_alloc_in_ctxr_window(&win, size, memory_type);
	if (!*reloc) {
		ctxr_exec_warn_outside(&win, "no free 2 MiB aligned range fits the Linux image");
		return EFI_SUCCESS;
	}

	log_info("CTXR exec window [%#llx, %#llx): Linux image at %#llx, size %#llx\n",
		 win.base, win.base + win.size, (u64)(uintptr_t)*reloc, size);
	efi_warn_runtime_outside(&win);

	ret = efi_add_protocol(&handle->header, &efi_guid_linux_image_fixed,
			       NULL);
	if (ret != EFI_SUCCESS) {
		efi_free_pages((uintptr_t)*reloc, efi_size_in_pages(size));
		*reloc = NULL;
		return ret;
	}
	*reloc_size = size;

	return EFI_SUCCESS;
}

/**
 * efi_load_pe() - relocate EFI binary
 *
 * This function loads all sections from a PE binary into a newly reserved
 * piece of memory. On success the entry point is returned as handle->entry.
 * When a CTXR window is in use, a zboot image's kernel is loaded in its place,
 * see efi_unpack_zboot_for_ctxr().
 *
 * @handle:		loaded image handle
 * @efi:		pointer to the EFI binary
 * @efi_size:		size of @efi binary
 * @loaded_image_info:	loaded image protocol
 * Return:		status code
 */
efi_status_t efi_load_pe(struct efi_loaded_image_obj *handle,
			 void *efi, size_t efi_size,
			 struct efi_loaded_image *loaded_image_info)
{
	IMAGE_NT_HEADERS32 *nt;
	IMAGE_DOS_HEADER *dos;
	IMAGE_SECTION_HEADER *sections;
	int num_sections;
	void *efi_reloc;
	int i;
	const IMAGE_BASE_RELOCATION *rel;
	unsigned long rel_size;
	int rel_idx = IMAGE_DIRECTORY_ENTRY_BASERELOC;
	uint64_t image_base;
	unsigned long virt_size = 0;
	u64 alloc_size;
	int supported = 0;
	void *file __maybe_unused = efi;
	size_t file_size __maybe_unused = efi_size;
	void *unpacked = NULL;
	size_t unpacked_size;
	efi_status_t ret;

	ret = efi_check_pe(efi, efi_size, (void **)&nt);
	if (ret != EFI_SUCCESS) {
		log_err("Not a PE-COFF file\n");
		return EFI_LOAD_ERROR;
	}

	for (i = 0; machines[i]; i++)
		if (machines[i] == nt->FileHeader.Machine) {
			supported = 1;
			break;
		}

	if (!supported) {
		log_err("Machine type 0x%04x is not supported\n",
			nt->FileHeader.Machine);
		return EFI_LOAD_ERROR;
	}

	num_sections = nt->FileHeader.NumberOfSections;
	sections = (void *)&nt->OptionalHeader +
			    nt->FileHeader.SizeOfOptionalHeader;

	if (efi_size < ((void *)sections + sizeof(sections[0]) * num_sections
			- efi)) {
		log_err("Invalid number of sections: %d\n", num_sections);
		return EFI_LOAD_ERROR;
	}

	/* Authenticate an image */
	if (efi_image_authenticate(efi, efi_size)) {
		handle->auth_status = EFI_IMAGE_AUTH_PASSED;
	} else {
		handle->auth_status = EFI_IMAGE_AUTH_FAILED;
		log_err("Image not authenticated\n");
	}
	if (IS_ENABLED(CONFIG_EFI_AURORA_MEASURE))
		efi_aurora_measure(efi, efi_size,
				   handle->auth_status == EFI_IMAGE_AUTH_PASSED);
	/* Audit: the failure is recorded above, and the image still runs. */
	if (handle->auth_status == EFI_IMAGE_AUTH_FAILED &&
	    efi_secure_boot_audit()) {
		log_warning("Secure Boot audit: starting an image that is not authenticated\n");
		handle->auth_status = EFI_IMAGE_AUTH_PASSED;
	}

	efi_unpack_zboot_for_ctxr(efi, efi_size,
				  handle->auth_status == EFI_IMAGE_AUTH_PASSED,
				  &unpacked, &unpacked_size);
	if (unpacked) {
		efi = unpacked;
		efi_size = unpacked_size;
		if (efi_check_pe(efi, efi_size, (void **)&nt) != EFI_SUCCESS ||
		    nt->FileHeader.Machine != IMAGE_FILE_MACHINE_ARM64 ||
		    nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC) {
			log_err("zboot: the kernel is not an arm64 PE image\n");
			ret = EFI_LOAD_ERROR;
			goto err;
		}
		num_sections = nt->FileHeader.NumberOfSections;
		sections = (void *)&nt->OptionalHeader +
			   nt->FileHeader.SizeOfOptionalHeader;
		if (efi_size < ((void *)sections +
				sizeof(sections[0]) * num_sections - efi)) {
			log_err("zboot: invalid number of sections: %d\n",
				num_sections);
			ret = EFI_LOAD_ERROR;
			goto err;
		}
	}

	/* Calculate upper virtual address boundary */
	for (i = num_sections - 1; i >= 0; i--) {
		IMAGE_SECTION_HEADER *sec = &sections[i];

		virt_size = max_t(unsigned long, virt_size,
				  sec->VirtualAddress + section_size(sec));
	}

	alloc_size = virt_size;

	/* Read 32/64bit specific header bits */
	if (nt->OptionalHeader.Magic == IMAGE_NT_OPTIONAL_HDR64_MAGIC) {
		IMAGE_NT_HEADERS64 *nt64 = (void *)nt;
		IMAGE_OPTIONAL_HEADER64 *opt = &nt64->OptionalHeader;
		image_base = opt->ImageBase;
		efi_set_code_and_data_type(loaded_image_info, opt->Subsystem);
		handle->image_type = opt->Subsystem;
		ret = efi_place_linux_in_ctxr_window(handle, efi, virt_size,
						     loaded_image_info->image_code_type,
						     &efi_reloc, &alloc_size);
		if (ret != EFI_SUCCESS)
			goto err;
		if (!efi_reloc)
			efi_reloc = efi_alloc_aligned_pages(virt_size,
							    loaded_image_info->image_code_type,
							    opt->SectionAlignment);
		if (!efi_reloc) {
			log_err("Out of memory\n");
			ret = EFI_OUT_OF_RESOURCES;
			goto err;
		}
		handle->entry = efi_reloc + opt->AddressOfEntryPoint;
		rel_size = opt->DataDirectory[rel_idx].Size;
		rel = efi_reloc + opt->DataDirectory[rel_idx].VirtualAddress;
	} else if (nt->OptionalHeader.Magic == IMAGE_NT_OPTIONAL_HDR32_MAGIC) {
		IMAGE_OPTIONAL_HEADER32 *opt = &nt->OptionalHeader;
		image_base = opt->ImageBase;
		efi_set_code_and_data_type(loaded_image_info, opt->Subsystem);
		handle->image_type = opt->Subsystem;
		efi_reloc = efi_alloc_aligned_pages(virt_size,
						    loaded_image_info->image_code_type,
						    opt->SectionAlignment);
		if (!efi_reloc) {
			log_err("Out of memory\n");
			ret = EFI_OUT_OF_RESOURCES;
			goto err;
		}
		handle->entry = efi_reloc + opt->AddressOfEntryPoint;
		rel_size = opt->DataDirectory[rel_idx].Size;
		rel = efi_reloc + opt->DataDirectory[rel_idx].VirtualAddress;
	} else {
		log_err("Invalid optional header magic %x\n",
			nt->OptionalHeader.Magic);
		ret = EFI_LOAD_ERROR;
		goto err;
	}

#if IS_ENABLED(CONFIG_EFI_TCG2_PROTOCOL)
	/* Measure an PE/COFF image */
	ret = tcg2_measure_pe_image(file, file_size, handle, loaded_image_info);
	if (ret == EFI_SECURITY_VIOLATION) {
		/*
		 * TCG2 Protocol is installed but no TPM device found,
		 * this is not expected.
		 */
		log_err("PE image measurement failed, no tpm device found\n");
		efi_free_pages((uintptr_t)efi_reloc,
			       efi_size_in_pages(alloc_size));
		goto err;
	}

#endif

	/* Copy PE headers */
	memcpy(efi_reloc, efi,
	       sizeof(*dos)
		 + sizeof(*nt)
		 + nt->FileHeader.SizeOfOptionalHeader
		 + num_sections * sizeof(IMAGE_SECTION_HEADER));

	/* Load sections into RAM */
	for (i = num_sections - 1; i >= 0; i--) {
		IMAGE_SECTION_HEADER *sec = &sections[i];
		u32 copy_size = section_size(sec);

		if (copy_size > sec->SizeOfRawData) {
			copy_size = sec->SizeOfRawData;
			memset(efi_reloc + sec->VirtualAddress, 0,
			       sec->Misc.VirtualSize);
		}
		memcpy(efi_reloc + sec->VirtualAddress,
		       efi + sec->PointerToRawData,
		       copy_size);
	}

	/* Run through relocations */
	if (efi_loader_relocate(rel, rel_size, efi_reloc,
				(unsigned long)image_base,
				virt_size) != EFI_SUCCESS) {
		efi_free_pages((uintptr_t)efi_reloc,
			       efi_size_in_pages(alloc_size));
		ret = EFI_LOAD_ERROR;
		goto err;
	}

	/* Flush cache */
	flush_cache(map_to_sysmem(efi_reloc),
		    ALIGN(virt_size, EFI_CACHELINE_SIZE));

	/*
	 * If on x86 a write affects a prefetched instruction,
	 * the prefetch queue is invalidated.
	 */
	if (!CONFIG_IS_ENABLED(X86))
		invalidate_icache_all();

	/* Populate the loaded image interface bits */
	loaded_image_info->image_base = efi_reloc;
	loaded_image_info->image_size = alloc_size;

	if (handle->auth_status == EFI_IMAGE_AUTH_PASSED)
		ret = EFI_SUCCESS;
	else
		ret = EFI_SECURITY_VIOLATION;

err:
	if (unpacked)
		efi_free_pages((uintptr_t)unpacked,
			       efi_size_in_pages(unpacked_size));
	return ret;
}
