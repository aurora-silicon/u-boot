#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""
Check that U-Boot can run on every Mac in a set of device trees.

usage: apple_io_map_check.py [--u-boot DIR] [--json] DTB-OR-DIR...

U-Boot stops with "Unsupported SoC" on a chip that apple_soc_io_map() doesn't
list, and resets when a driver touches a register that the chip's map leaves
out. For each device tree this collects the enabled devices that a U-Boot
driver binds to, everything they refer to (power domains, DARTs, PHYs,
mailboxes, pins, clocks, resets), translates their registers to CPU addresses
and looks them up in the map. Exits with 1 if a chip or an address is missing.

It can't see addresses that are written into U-Boot's code, or changes that
the loader makes to the device tree.

--json prints one line per Mac and check instead, and adds: do U-Boot's disk,
USB and keyboard drivers match the device tree, and which of U-Boot's panic()
calls can this Mac reach. "ok": null means that only a running Mac can tell.
"limit" names what won't work in U-Boot but doesn't keep the Mac from starting.
"""
import argparse
import json
import pathlib
import re
import struct
import sys

# iPhones, iPads and other devices that U-Boot isn't built for. A chip that is
# neither here nor in apple_soc_io_map() is an error.
NOT_MACS = {'apple,' + c for c in (
    's5l8960x', 't7000', 't7001', 's8000', 's8001', 's8003',
    't8010', 't8011', 't8012', 't8015')}

# (board, device): known gaps. Remove an entry together with its fix.
KNOWN_GAPS = {
    # The Mac Pro's slots. A normal start from the internal disk doesn't use them.
    ('apple,j180d', '/soc@200000000/pcie@1680000000'),
    ('apple,j180d', '/soc@2200000000/pcie@1680000000'),
}

# Drivers of these classes only run when a device refers to them.
PROVIDERS = {'CLK', 'GPIO', 'I2C', 'IOMMU', 'MAILBOX', 'PHY',
             'PINCTRL', 'POWER_DOMAIN', 'RESET', 'SIMPLE_BUS', 'SPI', 'SYSCON'}

# Boards whose device tree has no internal disk yet.
NO_DISK = {'apple,j833ct'}

# Chips whose disk has placeholder addresses that the loader fills in. The real
# ones are checked in test/py/tests/test_apple_mem_map.py.
DISK_FROM_LOADER = {'apple,t8132'}

# Every panic() in the code an Apple start runs through. A new one has to be
# added here, and to proof() if the device tree decides about it.
PANICS = {
    'Unsupported SoC': 'chip-listed',
    'Insufficient RAM for page table': 'panic-page-tables',
    'PTE %p (%llx) is not a block': 'panic-page-tables',
    'PTE %p (%llx) for addr=%llx should be a table': 'panic-page-tables',
    'Page table pointer not setup': 'panic-page-tables',
    'Emergency page table not setup': 'panic-page-tables',
    '%s: ANS controller shutdown failed': 'panic-disk-stop',
    '%s: ANS sleep not acknowledged': 'panic-disk-stop',
    'MTP: refusing OS entry after handoff error': 'panic-keyboard-handover',
    'MTP: refusing OS entry after DART retention error': 'panic-keyboard-handover',
    'MTP handoff publication failed': 'panic-keyboard-handover',
}

REFS = {  # property: name of the provider's cell count
    'power-domains': '#power-domain-cells', 'iommus': '#iommu-cells',
    'phys': '#phy-cells', 'mboxes': '#mbox-cells', 'resets': '#reset-cells',
    'clocks': '#clock-cells', 'apple,sart': None, 'pinctrl-0': None,
}


class Bad(Exception):
    pass


def u32s(data):
    data = data or b''
    return struct.unpack('>%dI' % (len(data) // 4), data[:len(data) // 4 * 4])


def strings(data):
    return [s.decode() for s in (data or b'').split(b'\0') if s]


def number(cells):
    value = 0
    for cell in cells:
        value = value << 32 | cell
    return value


class Node:
    def __init__(self, name, parent):
        self.name, self.parent, self.props = name, parent, {}

    def path(self):
        return (self.parent.path() + '/' if self.parent else '') + self.name

    def cell(self, name, default):
        value = u32s(self.props.get(name))
        return value[0] if value else default

    def compatible(self):
        return strings(self.props.get('compatible'))

    def enabled(self):
        node = self
        while node:
            if strings(node.props.get('status', b'okay'))[:1] not in (['okay'], ['ok']):
                return False
            node = node.parent
        return True

    def translate(self, addr):
        """Address on this node's child bus to CPU address, None if not mapped"""
        node = self
        while node.parent:
            if 'ranges' not in node.props:
                return None
            ranges = u32s(node.props['ranges'])
            child, size = node.cell('#address-cells', 2), node.cell('#size-cells', 1)
            parent = node.parent.cell('#address-cells', 2)
            step = child + parent + size
            for i in range(0, len(ranges), step):
                # The upper cell of a three-cell (PCI) address holds flags
                start = number(ranges[i:i + child][-2:])
                to = number(ranges[i + child:i + child + parent])
                length = number(ranges[i + child + parent:i + step])
                if start <= addr < start + length:
                    addr += to - start
                    break
            else:
                if ranges:
                    return None
            node = node.parent
        return addr

    def registers(self):
        """(CPU address or None if the bus doesn't reach it, size)"""
        reg, bus = u32s(self.props.get('reg')), self.parent
        if not reg or not bus:
            return
        if any('pmgr-pwrstate' in c for c in self.compatible()):
            # An offset into the power manager's registers
            for base, _ in list(bus.registers())[:1]:
                yield None if base is None else base + reg[0], 4
            return
        ac, sc = bus.cell('#address-cells', 2), bus.cell('#size-cells', 1)
        if not sc or ac > 2:
            return      # a device on I2C, SPI or PCI, not a register
        for i in range(0, len(reg) - ac - sc + 1, ac + sc):
            addr = bus.translate(number(reg[i:i + ac]))
            size = number(reg[i + ac:i + ac + sc])
            if size:
                yield addr, size
        if self.cell('#address-cells', 2) == 3:     # PCI: where its devices' BARs go
            ranges = u32s(self.props.get('ranges'))
            step = 3 + ac + self.cell('#size-cells', 2)
            for i in range(0, len(ranges), step):
                yield (bus.translate(number(ranges[i + 3:i + 3 + ac])),
                       number(ranges[i + 3 + ac:i + step]))


def parse(blob):
    """Flat device tree to a list of nodes, the root first"""
    magic, _, struct_off, string_off = struct.unpack('>4I', blob[:16])
    if magic != 0xd00dfeed:
        raise Bad('not a device tree')
    nodes, node, pos = [], None, struct_off
    while True:
        token, = struct.unpack_from('>I', blob, pos)
        pos += 4
        if token == 1:
            end = blob.index(b'\0', pos)
            node = Node(blob[pos:end].decode(), node)
            nodes.append(node)
            pos = (end + 4) & ~3
        elif token == 2:
            node = node.parent
        elif token == 3:
            size, name = struct.unpack_from('>2I', blob, pos)
            name = blob[string_off + name:blob.index(b'\0', string_off + name)]
            node.props[name.decode()] = blob[pos + 8:pos + 8 + size]
            pos = (pos + 8 + size + 3) & ~3
        elif token == 9:
            return nodes


def chip_maps(source):
    """{chip compatible: [(start, end)]} from board.c"""
    tables = {}
    for name, body in re.findall(r'mm_region (\w+_io_map)\[\] = \{(.*?)\n\};', source, re.S):
        found = re.findall(r'\.phys = (0x[0-9a-f]+),\s*\.size = ([^,]+),', body)
        if len(found) != body.count('.virt') or not found:
            raise Bad('%s: entries not understood' % name)
        tables[name] = []
        for phys, size in found:
            total = 0
            for term in size.split('+'):
                m = re.fullmatch(r'(0x[0-9a-f]+)|(?:(\d+)(?:UL)? \* )?SZ_(\d+)([KMG])',
                                 term.strip())
                if not m:
                    raise Bad('%s: size %s not understood' % (name, size))
                total += int(m[1], 16) if m[1] else \
                    int(m[2] or 1) * int(m[3]) << {'K': 10, 'M': 20, 'G': 30}[m[4]]
            tables[name].append((int(phys, 16), int(phys, 16) + total))
    if ' *apple_soc_io_map(int *nio)' not in source:
        raise Bad('no apple_soc_io_map()')
    code = source.split(' *apple_soc_io_map(int *nio)')[1].split('return NULL;')[0]
    chips, pending = {}, []
    for chip, table in re.findall(r'is_compatible\("([^"]+)"\)|APPLE_IO_MAP\((\w+)\)', code):
        if chip:
            pending.append(chip)
        else:
            chips.update((c, tables[table]) for c in pending)
            pending = []
    if not chips or pending:
        raise Bad('chip list in apple_soc_io_map() not understood')
    return chips


def driver_tables(tree):
    """(uclass, [compatible], file) for each U-Boot driver that knows Apple devices"""
    for top in ('drivers', 'arch/arm/mach-apple'):
        for path in sorted((tree / top).rglob('*.c')):
            source = path.read_text(errors='replace')
            if '"apple,' not in source and '"snps,dwc3' not in source:
                continue
            tables = {name: re.findall(r'\.compatible\s*=\s*"([^"]+)"', body) for name, body in
                      re.findall(r'udevice_id (\w+)\[\] = \{(.*?)\n\};', source, re.S)}
            for body in re.findall(r'U_BOOT_DRIVER\(\w+\) = \{(.*?)\n\};', source, re.S):
                uclass = re.search(r'\.id\s*=\s*UCLASS_(\w+)', body)
                match = re.search(r'\.of_match\s*=\s*(?:of_match_ptr\()?(\w+)', body)
                if uclass and match and match[1] in tables:
                    yield uclass[1], tables[match[1]], path


def driver_compatibles(tree):
    """What U-Boot's drivers and board code look for, without the PROVIDERS"""
    found = set()
    for uclass, names, _ in driver_tables(tree):
        if uclass not in PROVIDERS:
            found.update(names)
    board = (tree / 'arch/arm/mach-apple/board.c').read_text()
    found.update(re.findall(r'for_each_compatible_node\(\w+,\s*"([^"]+)"\)', board))
    if not found.intersection(('apple,nvme-ans2', 'apple,t8103-nvme-ans2')):
        raise Bad('Apple NVMe driver not found below %s/drivers' % tree)
    return found


def is_disk(node):
    return any(c.endswith('nvme-ans2') for c in node.compatible())


def devices(nodes, drivers, board):
    """Nodes U-Boot's drivers use, each with the device that needs it"""
    handles = {u32s(n.props['phandle'])[0]: n for n in nodes if 'phandle' in n.props}
    # The loader can switch the disk on, so its status in the file doesn't count
    todo = [(n, n) for n in nodes if drivers.intersection(n.compatible()) and
            (n.enabled() or is_disk(n)) and (board, n.path()) not in KNOWN_GAPS]
    seen = {}
    while todo:
        node, user = todo.pop()
        if node in seen:
            continue
        seen[node] = user
        if node.parent and node.parent.parent:
            todo.append((node.parent, user))
        for prop, cells in REFS.items():
            refs, i = u32s(node.props.get(prop)), 0
            while i < len(refs):
                target = handles.get(refs[i])
                i += 1
                if target:
                    todo.append((target, user))
                    i += target.cell(cells, 0) if cells else 0
        for target in u32s(node.props.get('iommu-map'))[1::4]:
            if target in handles:
                todo.append((handles[target], user))
    return seen


def check(blob, chips, drivers):
    """(board, number of addresses, [problem]); None for a device that isn't a Mac"""
    nodes = parse(blob)
    names = nodes[0].compatible()
    if NOT_MACS.intersection(names):
        return None
    chip = next((c for c in names if c in chips), None)
    if not chip:
        return names[0], 0, ['chip not in apple_soc_io_map(): ' + ' '.join(names)]
    used, count, problems = devices(nodes, drivers, names[0]), 0, []
    if names[0] not in NO_DISK and not any(is_disk(n) for n in used):
        problems.append('no disk that U-Boot has a driver for')
    for node, user in used.items():
        if chip in DISK_FROM_LOADER and is_disk(user) and not node.enabled():
            continue
        for start, size in node.registers():
            count += 1
            if start is None:
                problems.append('%s is outside the ranges of its bus' % node.path())
            elif not any(s <= start and start + size <= e for s, e in chips[chip]):
                problems.append('%#x (%s) not mapped, used by %s' %
                                (start, node.path(), user.path()))
    return names[0], count, problems


class Drivers:
    """What the proof needs to know from U-Boot's source"""
    def __init__(self, tree):
        self.any, self.keyboard = set(), set()
        for uclass, names, _ in driver_tables(tree):
            self.any.update(names)
            if uclass == 'KEYBOARD':
                self.keyboard.update(names)
        sart = (tree / 'arch/arm/mach-apple/sart.c').read_text()
        self.any.update(re.findall(r'is_compatible\(node, "([^"]+-sart)"\)', sart))
        nvme = (tree / 'drivers/nvme/nvme_apple.c').read_text()
        live = dict(re.findall(r'apple_nvme_hw (\w+) = \{[^}]*?\.post_m4 = (\w+)', nvme, re.S))
        # {compatible: is the disk's firmware left running for the OS}
        self.disk = {c: live[hw] == 'true' for c, hw in
                     re.findall(r'\.compatible = "([^"]+)",\s*\.data = \(ulong\)&(\w+)', nvme)}
        board = (tree / 'arch/arm/mach-apple/board.c').read_text()
        size = re.search(r'get_page_table_size\(void\)\n\{\n\treturn SZ_(\d+)([KM]);', board)
        self.table_space = (int(size[1]) << (20 if size[2] == 'M' else 10)) if size else 0
        defconfig = (tree / 'configs/apple_m1_defconfig').read_text()
        banks = re.search(r'^CONFIG_NR_DRAM_BANKS=(\d+)$', defconfig, re.M)
        self.banks = int(banks[1]) if banks else 16
        if not self.keyboard or not self.disk or not size:
            raise Bad('keyboard driver, disk driver or page table size not understood')

        files = list((tree / 'arch/arm/mach-apple').glob('*.c'))
        files += [tree / 'arch/arm/cpu/armv8/cache_v8.c']
        files += {path for _, names, path in driver_tables(tree)
                  if any(c.startswith('apple,') for c in names)}
        self.new_panics = []
        for path in sorted(set(files)):
            for text in re.findall(r'\bpanic\(\s*"([^"]*)', path.read_text(errors='replace')):
                if not any(text.startswith(known) for known in PANICS):
                    self.new_panics.append('%s: %s' % (path.relative_to(tree), text))


def page_table_room(regions, space):
    """How many memory ranges fit after the I/O map, if each needs its own tables"""
    tables = {0} | {('1', s >> 39) for s, _ in regions}
    for start, end in regions:
        # A block that doesn't fill 1 GiB (2 MiB) needs a table for the next level
        for edge in (start, end):
            if edge & ((1 << 30) - 1):
                tables.add(('2', edge >> 30))
            if edge & ((1 << 21) - 1):
                tables.add(('3', edge >> 21))
    # Everything exists twice (the emergency tables). A memory range needs at
    # most two tables at either end; so does the framebuffer. One more for the
    # 512 GiB block the memory is in.
    return (space // 4096 // 2 - len(tables) - 1 - 4) // 4


def unmatched(node, props, handles, known):
    """What this device needs and U-Boot has no driver for"""
    missing = []
    for prop in props:
        refs, i = u32s(node.props.get(prop)), 0
        while i < len(refs):
            target = handles.get(refs[i])
            i += 1
            if target:
                i += target.cell(REFS[prop], 0) if REFS[prop] else 0
                if not known.intersection(target.compatible()):
                    missing.append('%s %s' % (prop, ' '.join(target.compatible())))
    return missing


def proof(blob, chips, compatibles, drivers):
    """[(check, True, False or None, why)] for a Mac's device tree"""
    nodes = parse(blob)
    names = nodes[0].compatible()
    handles = {u32s(n.props['phandle'])[0]: n for n in nodes if 'phandle' in n.props}
    lines = []

    listed = any(c in chips for c in names)
    lines.append(('chip-listed', listed, ('' if listed else 'stops with "Unsupported SoC": ') +
                  ' '.join(names[1:])))
    if listed:
        _, count, problems = check(blob, chips, compatibles)
        problems = [p for p in problems if not p.startswith('no disk')]
        lines.append(('registers-mapped', not problems, '%d of %d missing, first: %s' % (
            len(problems), count, problems[0]) if problems else '%d addresses' % count))
    else:
        lines.append(('registers-mapped', False, 'no map for this chip'))

    disks = [n for n in nodes if is_disk(n)]
    bound = [(n, next((c for c in n.compatible() if c in drivers.disk), None)) for n in disks]
    needs = [m for n, c in bound if c for m in
             unmatched(n, ('mboxes', 'apple,sart', 'power-domains', 'resets'),
                       handles, drivers.any)]
    ok = bool(bound) and all(c for _, c in bound) and not needs
    lines.append(('disk-driver', ok, 'no disk in the device tree' if not disks else
                  'no driver for: ' + ', '.join(needs) if needs else
                  bound[0][1] or 'no driver for: ' + ' '.join(disks[0].compatible())))

    # U-Boot leaves out a port or keyboard it has no driver for and goes on
    ports = [n for n in nodes if n.enabled() and any('dwc3' in c for c in n.compatible())]
    lost, reasons = 0, set()
    for port in ports:
        missing = unmatched(port, ('iommus', 'phys', 'power-domains', 'resets'),
                            handles, drivers.any)
        if not compatibles.intersection(port.compatible()):
            missing.append(' '.join(port.compatible()))
        lost += bool(missing)
        reasons.update(missing)
    lines.append(('usb-driver', True, '%d of %d ports' % (len(ports) - lost, len(ports)) +
                  (', no driver for: ' + ', '.join(sorted(reasons)) if lost else ''),
                  'no USB on %d of %d ports in U-Boot' % (lost, len(ports)) if lost else ''))

    laptop = strings(nodes[0].props.get('chassis-type')) == ['laptop']
    keyboards = [n for n in nodes if n.enabled() and drivers.keyboard.intersection(n.compatible())]
    lines.append(('keyboard-driver', True, ' '.join(keyboards[0].compatible()) if keyboards else
                  'no driver for the built-in keyboard, or it is missing in the device tree'
                  if laptop else 'no built-in keyboard',
                  'no built-in keyboard in U-Boot' if laptop and not keyboards else ''))
    helpers = [handles.get(v) for n in keyboards for v in u32s(n.props.get('apple,helper-cpu'))[:1]]
    lines.append(('panic-list', not drivers.new_panics,
                  'not classified: ' + '; '.join(drivers.new_panics) if drivers.new_panics else
                  'every panic() on the way is known'))
    if listed:
        room = page_table_room(next(chips[c] for c in names if c in chips), drivers.table_space)
        lines.append(('panic-page-tables', room >= drivers.banks or None,
                      'room for %d memory ranges that share no table; U-Boot takes up to %d, '
                      'and the loader decides how many there are' % (room, drivers.banks)))
    stops = [n for n, c in bound if c and not drivers.disk[c]]
    lines.append(('panic-disk-stop', None if stops else True,
                  "only if the disk's firmware doesn't confirm the stop before the OS starts"
                  if stops else 'the disk is handed over running'))
    mtp = [h for h in helpers if h and 'apple,mtp' in h.compatible()]
    lines.append(('panic-keyboard-handover', None if mtp else True,
                  'only if the handover of the running keyboard fails' if mtp else
                  'no keyboard processor is handed over'))
    return names[0], [line if len(line) == 4 else line + ('',) for line in lines]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--u-boot', type=pathlib.Path,
                        default=pathlib.Path(__file__).resolve().parents[1])
    parser.add_argument('--json', action='store_true')
    parser.add_argument('dtb', nargs='+', type=pathlib.Path)
    args = parser.parse_args()
    chips = chip_maps((args.u_boot / 'arch/arm/mach-apple/board.c').read_text())
    drivers = driver_compatibles(args.u_boot)
    files = [f for p in args.dtb for f in (sorted(p.glob('*.dtb')) if p.is_dir() else [p])]
    macs = failed = 0
    known = Drivers(args.u_boot) if args.json else None
    for path in files:
        if args.json:
            blob = path.read_bytes()
            if NOT_MACS.intersection(parse(blob)[0].compatible()):
                continue
            macs += 1
            board, lines = proof(blob, chips, drivers, known)
            failed += any(ok is False for _, ok, _, _ in lines)
            for name, ok, why, limit in lines:
                print(json.dumps({
                    'board': board.split(',')[-1], 'variant': '*', 'stage': 'uboot',
                    'check': name, 'ok': ok, 'why': why, 'limit': limit,
                    'source': 'tools/apple_io_map_check.py --json ' + path.name}))
            continue
        result = check(path.read_bytes(), chips, drivers)
        if not result:
            continue
        macs += 1
        board, count, problems = result
        print('%-12s %3d addresses, %s' %
              (board, count, 'FAIL, %d problems' % len(problems) if problems else 'ok'))
        for problem in problems:
            print('    ' + problem)
        failed += bool(problems)
    if not macs:
        raise Bad('no Mac device trees found')
    print('%d Macs, %d failed' % (macs, failed), file=sys.stderr if args.json else sys.stdout)
    return failed != 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Bad as err:
        sys.exit('%s: %s' % (sys.argv[0], err))
