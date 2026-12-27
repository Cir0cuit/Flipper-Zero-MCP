"""ctypes access to the GUI code of real firmware, compiled by ``build.sh``."""
import ctypes, os
from flipper_zero_mcp.screen import ScreenFrame
P=ctypes.c_void_p
KEYS={"up":0,"down":1,"right":2,"left":3,"ok":4,"back":5}
TYPES={"press":0,"release":1,"short":2,"long":3,"repeat":4}
class FW:
    def __init__(s,name,libs):
        s.name=name; L=s.L=ctypes.CDLL(os.path.join(libs,f"lib_{name}.so"),mode=os.RTLD_LAZY)
        for f in ("h_text_input","h_byte_input","h_number_input","h_submenu","h_vil","h_popup","h_dialog","h_menu"):
            if hasattr(L,f): getattr(L,f).restype=P
        L.h_fb.restype=ctypes.POINTER(ctypes.c_uint8); L.h_tbuf.restype=P; L.h_bbuf.restype=P; L.h_str.argtypes=[ctypes.c_int]*4+[ctypes.c_char_p]
        L.h_init(); s.orient=0; s.lefty=0
    def keep(s,text):
        """The C side stores the pointer, so the bytes must outlive the call."""
        s._kept=getattr(s,"_kept",[]); s._kept.append(text.encode()); return s._kept[-1]
    def dark(s,d): s.L.h_dark(int(d))
    def begin(s,orient=0,left=False):
        s.L.h_left(int(left)); o=orient
        if left and o<2: o^=1
        s.o=o; s.L.h_begin(o)
    def draw(s,view,y=0,**k):
        s.begin(**k)
        if y: s.L.h_frame(y,64-y)
        s.L.h_draw(P(view)); return s.frame()
    def frame(s): return ScreenFrame(data=bytes(s.L.h_fb()[:1024]),orientation=s.o)
    def key(s,view,key,kind="short"): return s.L.h_input(P(view),KEYS[key],TYPES[kind])
    def text_input(s,header="Name",init="",size=64,clear=False): return s.L.h_text_input(s.keep(header),init.encode(),size,int(clear))
    @property
    def text(s): return ctypes.string_at(s.L.h_tbuf()).decode('latin-1')
    def byte_input(s,data,header="Enter hex"):
        ctypes.memmove(s.L.h_bbuf(),bytes(data),len(data)); s.nb=len(data); return s.L.h_byte_input(s.keep(header),len(data))
    @property
    def bytes(s): return ctypes.string_at(s.L.h_bbuf(),s.nb)
    def arr(s,xs): return (ctypes.c_char_p*len(xs))(*[x.encode() for x in xs])
    def submenu(s,header,items,sel): return s.L.h_submenu(s.keep(header),s.arr(items),len(items),sel)
    def vil(s,items,vals,sel): return s.L.h_vil(s.arr(items),s.arr(vals),len(items),sel)
    def menu(s,items,sel): s._k=s.arr(items); return s.L.h_menu(s._k,len(items),sel)
    def popup(s,h,hx,hy,t,tx,ty): s._k=(h.encode(),t.encode()); return s.L.h_popup(s._k[0],hx,hy,s._k[1],tx,ty)
    def dialog(s,h,t,l="",c="",r=""): s._k=[x.encode() for x in (h,t,l,c,r)]; return s.L.h_dialog(*s._k)
    def number_input(s,cur,mn,mx,header="Number"): return s.L.h_number_input(s.keep(header),cur,mn,mx)
