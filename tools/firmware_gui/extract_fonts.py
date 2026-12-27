import sys
src,out=sys.argv[1:]
t=open(src,'rb').read().decode('latin-1')
o=['#include "u8g2.h"']
for n in ["haxrcorp4089_tr","helvB08_tr","profont11_mr","profont22_tn","5x7_tr","micro_tr"]:
    i=t.index(f"const uint8_t u8g2_font_{n}["); j=t.index('";',i)+2
    o.append(t[i:j])
open(out,'w',encoding='latin-1').write('\n'.join(o))
