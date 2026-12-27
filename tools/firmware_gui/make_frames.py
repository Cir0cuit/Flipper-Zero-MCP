"""Draw the test frames ``tests/data/firmware_*.json`` with the GUI code of real firmware.

usage: python tools/firmware_gui/make_frames.py <directory with the lib_*.so files>
"""
# ruff: noqa
import base64
import json
import random
import sys
import zlib
from pathlib import Path

from fwgui import FW
from menus import MENUS, SETTINGS

from flipper_zero_mcp.keyboard import MOMENTUM, STOCK, UNLEASHED, KeyboardModel

DATA = Path(__file__).resolve().parents[2] / "tests" / "data"


def screens(libs):
    """Softkey bars, the crash screen and a pairing code: normal, dark, left-handed."""
    out=[]
    NAMES={"official":"Official","mntm":"Momentum","unl":"Unleashed","rm":"RM"}
    for n,fork in NAMES.items():
        fw=FW(n, libs)
        for dark in (0,1) if n in("mntm","rm") else (0,):
            for left in (False,True):
                fw.dark(dark)
                def add(kind,fr): out.append({"fork":fork,"dark":bool(dark),"left_handed":left,"kind":kind,"orientation":fr.orientation,"data":base64.b64encode(zlib.compress(fr.data,9)).decode()})
                def bar(*b):
                    fw.begin(left=left)
                    for i,l in b: fw.L.h_btn(i,l.encode())
                    return fw.frame()
                add("read_raw",bar((0,"Erase"),(1,"Send"),(2,"Save")))
                add("saved_key",bar((1,"Send")))
                add("received_signal",bar((1,"Send"),(2,"Save")))
                add("crash",fw.draw(fw.popup("Flipper crashed\n and was rebooted",64,14,"out of memory",64,37),y=13,left=left))
                fw.begin(left=left); fw.L.h_str(1,30,30,1,b"482913"); add("pairing",fw.frame())
                fw.dark(0)
    return out


def keyboards(libs):
    """Keyboards in random states, with the state the C code was in."""
    random.seed(20261226); out=[]
    enc=lambda fr: base64.b64encode(zlib.compress(fr.data,9)).decode()
    for n,fork,lay in (("official","Official",STOCK),("unl","Unleashed",UNLEASHED),("mntm","Momentum",MOMENTUM),("rm","RM",MOMENTUM)):
        fw=FW(n, libs)
        for t in range(24):
            dark=n in("mntm","rm") and t%4==3; left=t%5==4; fw.dark(dark)
            init=["","Garage_1","RAW_20261226","Hello World"][t%4 if t<8 else random.randrange(4)]; clr=bool(init) and t%2==1
            v=fw.text_input(init=init,size=40,clear=clr); m=KeyboardModel(init,clear_default_text=clr,buffer_size=40,layout=lay)
            for i in range(0 if t<8 else random.randint(1,25)):
                k=random.choice(["up","down","left","right","ok","back"])
                if (m.selected_key in("ENTER","SWITCH") or m.cursor_select) and k=="ok": continue
                kd="long" if k=="back" else "short"; m.press(k,kd); fw.key(v,k,kd)
            assert fw.text==m.text
            fr=fw.draw(v,left=left)
            out.append(dict(fork=fork,kind="text",dark=dark,orientation=fr.orientation,layout="momentum" if lay is MOMENTUM else "stock",cursor=None if m.cursor_select else list(m.cursor),highlighted=m.clear_default_text,text=m.text,data=enc(fr)))
        if n in("mntm","rm"):
            for steps in ((),("right","right"),("up","right")):
                v=fw.text_input(init="ab",size=40); 
                for _ in range(12): fw.key(v,"left")
                m=KeyboardModel("ab",layout=lay,buffer_size=40)
                for _ in range(12): m.press("left")
                while m.selected_key!="SWITCH": m.press("left"); fw.key(v,"left")
                fw.key(v,"ok")
                for k in steps: fw.key(v,k)
                fr=fw.draw(v); out.append(dict(fork=fork,kind="symbols",dark=False,orientation=fr.orientation,data=enc(fr)))
        fw.dark(0)
        v=fw.byte_input(bytes([0x12,0x34,0x56])); out.append(dict(fork=fork,kind="hex",dark=False,orientation=0,selected="0",data=enc(fw.draw(v))))
        fw.key(v,"right"); fw.key(v,"down"); out.append(dict(fork=fork,kind="hex",dark=False,orientation=0,selected="9",data=enc(fw.draw(v))))
        out.append(dict(fork=fork,kind="number",dark=False,orientation=0,data=enc(fw.draw(fw.number_input(5,0,100)))))
        out.append(dict(fork=fork,kind="menu",dark=False,orientation=0,data=enc(fw.draw(fw.submenu("Saved",["Rename","Delete","Info"],1)))))
    return out


def menus(libs):
    """Every state of two submenus and of a settings list, to walk through them."""
    out = []
    for n, fork in {"official": "Official", "mntm": "Momentum", "unl": "Unleashed", "rm": "RM"}.items():
        fw = FW(n, libs)
        for dark in (False, True) if n in ("mntm", "rm") else (False,):
            fw.dark(dark)
            shots = {}
            for title, items in MENUS.items():
                view, frames = fw.submenu("", items, 0), []
                for _ in items:
                    frames.append(fw.draw(view))
                    fw.key(view, "down")
                shots[title] = frames
            view, frames = fw.vil(*zip(*SETTINGS), 0), []
            for _ in SETTINGS:
                frames.append(fw.draw(view))
                fw.key(view, "down")
            shots["Settings"] = frames
            enc = lambda fr: base64.b64encode(zlib.compress(fr.data, 9)).decode()
            out.append({"fork": fork, "dark": dark, "menus": {t: [enc(f) for f in fs] for t, fs in shots.items()}})
            fw.dark(False)
    return out


for name, make in (("firmware_frames", screens), ("firmware_keyboards", keyboards), ("firmware_menus", menus)):
    frames = make(sys.argv[1])
    (DATA / f"{name}.json").write_text(json.dumps(frames, separators=(",", ":")))
    print(name, len(frames))
