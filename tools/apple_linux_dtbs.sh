#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
# Compile the Apple device trees of a Linux tree without configuring a kernel.
# usage: apple_linux_dtbs.sh LINUX OUT    (writes OUT/dtb/*.dtb)
#
# Linux's own dtc is built first: the trees use float values, which the
# distributions' dtc doesn't know. A sparse checkout is enough, see
# .github/workflows/apple.yml.
set -e
linux=$(realpath "$1")
mkdir -p "$2/dtc" "$2/dtb"
out=$(realpath "$2")
src=$linux/scripts/dtc
dts=$linux/arch/arm64/boot/dts/apple

cd "$out/dtc"
bison -d -o dtc-parser.tab.c "$src/dtc-parser.y"
flex -o dtc-lexer.lex.c "$src/dtc-lexer.l"
cc -O2 -DNO_YAML -I. -I"$src" -I"$src/libfdt" -o dtc \
	dtc-parser.tab.c dtc-lexer.lex.c "$src/dtc.c" "$src/flattree.c" \
	"$src/fstree.c" "$src/data.c" "$src/livetree.c" "$src/treesource.c" \
	"$src/srcpos.c" "$src/checks.c" "$src/util.c"

for file in "$dts"/*.dts; do
	name=$(basename "$file" .dts)
	cpp -nostdinc -undef -D__DTS__ -x assembler-with-cpp \
		-I"$src/include-prefixes" "$file" -o "$out/$name.i"
	./dtc -q -O dtb -i "$dts" -o "$out/dtb/$name.dtb" "$out/$name.i"
	rm "$out/$name.i"
done
