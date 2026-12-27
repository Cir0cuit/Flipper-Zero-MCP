import sys,re,os
from PIL import Image
src,out,*cfiles=sys.argv[1:]
names=set()
for c in cfiles: names|=set(re.findall(r"&([IA]_[A-Za-z0-9_]+)",open(c,errors='replace').read()))
png={}
for d,_,fs in os.walk(src):
    for f in fs:
        if f.endswith('.png'):
            stem=os.path.splitext(f)[0]
            png.setdefault('I_'+stem.replace('-','_'),os.path.join(d,f))
            if f.startswith('frame_') : png.setdefault('A_'+os.path.basename(d).replace('-','_'),os.path.join(d,'frame_01.png' if os.path.exists(os.path.join(d,'frame_01.png')) else f))
h=['#pragma once','#include <gui/icon.h>']; c=['#include "assets_icons.h"','#include <gui/icon_i.h>']
for n in sorted(names):
    if n in png:
        im=Image.open(png[n]).convert('RGBA'); bg=Image.new('RGBA',im.size,'white'); bg.alpha_composite(im); im=bg.convert('1',dither=0)
        w,hh=im.size; data=[0]
        for y in range(hh):
            for xb in range((w+7)//8):
                b=0
                for i in range(8):
                    x=xb*8+i
                    if x<w and im.getpixel((x,y))==0: b|=1<<i
                data.append(b)
    else: print('missing',n); w=hh=8; data=[0]*9
    h.append(f'extern const Icon {n};')
    c.append(f'static const uint8_t d_{n}[]={{{",".join(map(str,data))}}};static const uint8_t* const f_{n}[]={{d_{n}}};const Icon {n}={{.width={w},.height={hh},.frame_count=1,.frame_rate=0,.frames=f_{n}}};')
open(out+'/assets_icons.h','w').write('\n'.join(h)); open(out+'/assets_icons.c','w').write('\n'.join(c))
