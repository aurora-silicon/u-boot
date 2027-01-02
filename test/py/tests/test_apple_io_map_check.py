# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""tools/apple_io_map_check.py has to fail for a chip, die or register that U-Boot can't reach."""
import importlib.util
from pathlib import Path
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('check', REPO / 'tools/apple_io_map_check.py')
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

BOARD = (REPO / 'arch/arm/mach-apple/board.c').read_text()
CHIPS = tool.chip_maps(BOARD)
DRIVERS = tool.driver_compatibles(REPO)

# A two-die Mac: the disk on die 0, a USB port on die 1 with its power domain
TREE = '''/dts-v1/;
/ {
    compatible = "%(names)s";
    #address-cells = <2>; #size-cells = <2>;
    soc@200000000 {
        compatible = "simple-bus";
        #address-cells = <2>; #size-cells = <2>;
        ranges = <0x2 0x0 0x2 0x0 0x4 0x0>;
        nvme@393cc0000 {
            compatible = "apple,nvme-ans2", "apple,t8103-nvme-ans2";
            reg = <0x3 0x93cc0000 0x0 0x40000>;
            status = "%(disk)s";
        };
    };
    soc@2200000000 {
        compatible = "simple-bus";
        #address-cells = <2>; #size-cells = <2>;
        ranges = <0x2 0x0 0x22 0x0 0x4 0x0>;
        usb@382280000 {
            compatible = "apple,t8103-dwc3";
            reg = <0x3 0x82280000 0x0 0x100000>;
            power-domains = <&ps>;
            status = "%(usb)s";
        };
        pmgr@28e080000 {
            compatible = "syscon", "simple-mfd";
            #address-cells = <1>; #size-cells = <1>;
            reg = <0x%(pmgr)s 0x0 0x4000>;
            ps: power-controller@100 {
                compatible = "apple,t8103-pmgr-pwrstate", "apple,pmgr-pwrstate";
                reg = <0x100 4>;
                #power-domain-cells = <0>;
            };
        };
    };
};
'''


def run(tmp_path, chip, disk='okay', usb='okay', pmgr='2 0x8e080000', edit=lambda s: s):
    names = 'apple,j000", "%s", "apple,arm-platform' % chip
    source = edit(TREE % {'names': names, 'disk': disk, 'usb': usb, 'pmgr': pmgr})
    dtb = tmp_path / 'mac.dtb'
    subprocess.run(['dtc', '-q', '-O', 'dtb', '-o', str(dtb), '-'],
                   input=source, text=True, check=True)
    return tool.check(dtb.read_bytes(), CHIPS, DRIVERS)


def test_a_covered_two_die_mac_passes(tmp_path):
    board, count, problems = run(tmp_path, 'apple,t6022')
    assert (board, count, problems) == ('apple,j000', 4, [])


def test_a_new_chip_fails(tmp_path):
    assert 'chip not in apple_soc_io_map()' in run(tmp_path, 'apple,t9999')[2][0]


def test_a_second_die_the_map_leaves_out_fails(tmp_path):
    problems = run(tmp_path, 'apple,t6021')[2]
    assert [p.split()[0] for p in problems] == ['0x2382280000', '0x228e080100', '0x228e080000']


def test_a_power_domain_outside_the_map_fails(tmp_path):
    problems = run(tmp_path, 'apple,t6022', pmgr='2 0x00000000')[2]
    assert [p.split()[0] for p in problems] == ['0x2200000100', '0x2200000000']


def test_a_pcie_window_outside_the_map_fails(tmp_path):
    pcie = lambda s: s.replace('usb@382280000 {', '''pcie@380000000 {
            compatible = "apple,pcie";
            reg = <0x3 0x80000000 0x0 0x1000>;
            #address-cells = <3>; #size-cells = <2>;
            ranges = <0x2000000 0 0 0x2 0x0 0 0x1000>;
        };
        usb@382280000 {''')
    problems = run(tmp_path, 'apple,t6022', edit=pcie)[2]
    assert [p.split()[0] for p in problems] == ['0x2200000000']


def test_a_device_its_bus_does_not_reach_fails(tmp_path):
    problems = run(tmp_path, 'apple,t6022', pmgr='7 0x00000000')[2]
    assert len(problems) == 2 and all('outside the ranges' in p for p in problems)


def test_a_known_gap_hides_only_that_device(tmp_path, monkeypatch):
    usb = ('apple,j000', '/soc@2200000000/usb@382280000')
    monkeypatch.setattr(tool, 'KNOWN_GAPS', {usb})
    assert run(tmp_path, 'apple,t6021')[2] == []
    second = lambda s: s.replace('pmgr@28e080000 {', '''serial@391200000 {
            compatible = "apple,s5l-uart";
            reg = <0x3 0x91200000 0x0 0x1000>;
            power-domains = <&ps>;
        };
        pmgr@28e080000 {''')
    assert len(run(tmp_path, 'apple,t6021', edit=second)[2]) == 3


def test_a_disabled_device_is_left_out(tmp_path):
    assert run(tmp_path, 'apple,t6021', usb='disabled')[1:] == (1, [])


def test_a_disabled_disk_is_still_checked(tmp_path):
    problems = run(tmp_path, 'apple,t6022', disk='disabled',
                   edit=lambda s: s.replace('<0x2 0x0 0x2 0x0 0x4 0x0>',
                                            '<0x2 0x0 0x40 0x0 0x4 0x0>'))[2]
    assert [p.split()[0] for p in problems] == ['0x4193cc0000']


def test_a_mac_without_a_disk_fails(tmp_path):
    problems = run(tmp_path, 'apple,t6022',
                   edit=lambda s: s.replace('nvme-ans2', 'nvme-new'))[2]
    assert problems == ['no disk that U-Boot has a driver for']


@pytest.mark.parametrize('missing', [True, False], ids=['absent', 'unsupported'])
def test_j833ct_requires_a_supported_disk(tmp_path, missing):
    def edit(source):
        source = source.replace('apple,j000', 'apple,j833ct')
        if missing:
            return source + '/delete-node/ &{/soc@200000000/nvme@393cc0000};'
        return source.replace('nvme-ans2', 'nvme-new')

    problems = run(tmp_path, 'apple,t6022', edit=edit)[2]
    assert problems == ['no disk that U-Boot has a driver for']


def test_an_iphone_is_left_out(tmp_path):
    assert run(tmp_path, 'apple,t8010') is None


def test_code_the_tool_cannot_read_is_an_error():
    with pytest.raises(tool.Bad):
        tool.chip_maps(BOARD.replace('.size = SZ_1G,', '.size = NEW_SIZE,', 1))
    with pytest.raises(tool.Bad):
        tool.chip_maps(BOARD.replace('of_machine_is_compatible', 'is_soc'))


def prove(tmp_path, chip, drivers=None, edit=lambda s: s):
    run(tmp_path, chip, edit=edit)
    _, lines = tool.proof((tmp_path / 'mac.dtb').read_bytes(), CHIPS, DRIVERS,
                          drivers or tool.Drivers(REPO))
    assert len({line[0] for line in lines}) == len(lines)
    return {name: (ok, why, limit) for name, ok, why, limit in lines}


def test_the_proof_of_a_covered_mac_has_no_failure(tmp_path):
    lines = prove(tmp_path, 'apple,t6022')
    assert not [name for name, line in lines.items() if line[0] is False]
    assert {'chip-listed', 'registers-mapped', 'disk-driver', 'usb-driver', 'keyboard-driver',
            'panic-list', 'panic-page-tables', 'panic-disk-stop',
            'panic-keyboard-handover'} == set(lines)


def test_the_proof_fails_for_chip_die_and_disk(tmp_path):
    lines = prove(tmp_path, 'apple,t9999')
    assert lines['chip-listed'][0] is False and lines['registers-mapped'][0] is False
    assert prove(tmp_path, 'apple,t6021')['registers-mapped'][0] is False
    no_disk = lambda s: s.replace('nvme-ans2', 'nvme-new')
    assert prove(tmp_path, 'apple,t6022', edit=no_disk)['disk-driver'][0] is False
    mailbox = lambda s: s.replace('status = "okay";', 'mboxes = <&mb>;', 1).replace(
        'soc@2200000000 {', 'mb: mb { compatible = "apple,new-mailbox"; #mbox-cells = <0>; };'
        'soc@2200000000 {')
    assert prove(tmp_path, 'apple,t6022', edit=mailbox)['disk-driver'][0] is False


def test_the_proof_names_a_port_u_boot_leaves_out(tmp_path):
    phy = lambda s: s.replace('power-domains = <&ps>;', 'power-domains = <&ps>; phys = <&phy>;'
                              ).replace('soc@2200000000 {', 'phy: phy { compatible = '
                                        '"apple,new-phy"; #phy-cells = <0>; };soc@2200000000 {')
    assert prove(tmp_path, 'apple,t6022')['usb-driver'][2] == ''
    ok, why, limit = prove(tmp_path, 'apple,t6022', edit=phy)['usb-driver']
    assert ok and 'apple,new-phy' in why and limit == 'no USB on 1 of 1 ports in U-Boot'


def test_a_disk_that_has_to_stop_is_left_open(tmp_path):
    live = lambda s: s.replace('"apple,nvme-ans2", "apple,t8103', '"apple,t6050')
    assert prove(tmp_path, 'apple,t6022')['panic-disk-stop'][0] is None
    assert prove(tmp_path, 'apple,t6022', edit=live)['panic-disk-stop'][0] is True


def test_a_new_panic_fails_the_proof(tmp_path, monkeypatch):
    monkeypatch.delitem(tool.PANICS, 'Unsupported SoC')
    line = prove(tmp_path, 'apple,t6022', tool.Drivers(REPO))['panic-list']
    assert line[0] is False and 'board.c: Unsupported SoC' in line[1]
