#!/bin/bash
# Compile the GUI code of a Flipper Zero firmware for this computer: see README.md.
# usage: build.sh <name: official|unl|mntm|rm> <firmware checkout> <mlib checkout> <output dir>
set -euo pipefail
name=$1; fw=$(realpath "$2"); mlib=$(realpath "$3"); mkdir -p "$4"; out=$(realpath "$4")
cd "$(dirname "$0")"
py=${PYTHON:-python3}
work=$out/$name.build; mkdir -p "$work"
gui=$fw/applications/services/gui; mod=$gui/modules
src=("$gui"/{canvas,elements,icon,icon_animation,view}.c
     "$mod"/{text_input,byte_input,number_input,submenu,variable_item_list,popup,dialog_ex}.c)
flags=()
case $name in
    official) src+=("$mod/menu.c"); flags=(-DHAVE_MENU) ;;
    unl) ;;
    mntm) flags=(-DFORK_NS=momentum_settings '-DFORK_SETTINGS=<momentum/settings.h>' '-DFORK_PACKS=<momentum/asset_packs_i.h>') ;;
    rm) flags=(-DFORK_NS=cfw_settings '-DFORK_SETTINGS=<cfw/settings.h>' '-DFORK_PACKS=<cfw/asset_packs_i.h>') ;;
    *) echo "unknown firmware name: $name" >&2; exit 2 ;;
esac
"$py" icons.py "$fw/assets/icons" "$work" "${src[@]}"
"$py" extract_fonts.py "$fw/lib/u8g2/u8g2_fonts.c" "$work/fonts.c"  # the whole file takes minutes to compile
lib=("$fw"/lib/u8g2/{u8g2_bitmap,u8g2_box,u8g2_buffer,u8g2_circle,u8g2_d_memory,u8g2_font,u8g2_hvline,u8g2_intersection,u8g2_line,u8g2_ll_hvline,u8g2_setup,u8x8_8x8,u8x8_byte,u8x8_cad,u8x8_display,u8x8_gpio,u8x8_setup}.c)
[ -f "$fw/lib/toolbox/strint.c" ] && lib+=("$fw/lib/toolbox/strint.c")
# The M_STRING_UTF8 names collide with the current mlib; the fortified libc aborts on a one-byte
# overlap in a fork's draw code that is harmless on the device.
gcc -w -O1 -fPIC -shared -std=gnu2x -ffunction-sections -fdata-sections -Wl,--gc-sections \
    -D_GNU_SOURCE -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=0 -fno-stack-protector \
    -DM_STRING_UTF8_STARTING=M_STR1NG_UTF8_STARTING -DM_STRING_UTF8_DECODING_1=M_STR1NG_UTF8_DECODING_1 \
    -DM_STRING_UTF8_DECODING_2=M_STR1NG_UTF8_DECODING_2 -DM_STRING_UTF8_DOCODING_3=M_STR1NG_UTF8_DECODING_3 \
    -DM_STRING_UTF8_ERROR=M_STR1NG_UTF8_ERROR "${flags[@]}" -include furi.h -Istub -I"$work" -I"$mlib" \
    -I"$fw/furi" -I"$fw/applications/services" -I"$fw/lib/u8g2" -I"$fw/lib" -I"$fw" \
    host.c cap.c "$work/assets_icons.c" "${src[@]}" "${lib[@]}" "$work/fonts.c" "$fw/furi/core/string.c" \
    -lm -o "$out/lib_$name.so"
echo "built $out/lib_$name.so"
