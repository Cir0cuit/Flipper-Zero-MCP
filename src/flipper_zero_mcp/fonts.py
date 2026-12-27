"""The u8g2 fonts of the Flipper Zero firmware, as compact constants.

The four canvas fonts (``canvas_set_font`` in applications/services/gui/canvas.c) and the small
font the forks add for the battery percentage, byte for byte as they stand in
``lib/u8g2/u8g2_fonts.c`` (without the string literal's terminating NUL), in base 85. Official
firmware, Momentum, Unleashed and RogueMaster carry the same bytes. ``FontSecondary`` is not
repeated here: :mod:`flipper_zero_mcp.screen` already holds it. Origin and licence of each font
are in NOTICE.
"""

from __future__ import annotations

from base64 import b85decode

from .screen import _FONT_SECONDARY

__all__ = ["FONT_PRIMARY", "FONT_SECONDARY", "FONT_KEYBOARD", "FONT_BIG_NUMBERS", "FONT_BATTERY_PERCENT"]

#: ``FontPrimary``: u8g2_font_helvB08_tr, Adobe Helvetica Bold 11 px (ASCII 32-126).
FONT_PRIMARY = b85decode(
    "UjPFG1Ox&E1q%!R{s{gE{sCkH&jbk|1pwv*Aqava#X%AiA_y~gMMNb4BM^6?RU{aRnIa)mBp8VSBoC#YRcw+%TZ%|hW+4D25{Dv="
    "Od<(MqTy&n6p73v045NJBF;=AlE`KflSDF_2qy+H_rw4w3!@rUL=w>{Bnl}FqZ&m>6q0C(NJ0QA2QxNBBnK-BR;HCuWD<%1EC)i`"
    "1VsWZ1{7`u0WJn2;sgON41^+GQY;h;#bN+33x%T1M8X%z1OPDygQHDFA2JGsqRm82Nm~Ik4TYl3L`@`=Q6v)pG!BNMWl%PXNJ0{u"
    "Py#g!g`&kxMjTNj696_1g`&+wLZe7nBohEP3x%RZO-Uw_DFHYRg`&+wLXk`)ERqQTISqxP%|yZ?p;06g06GU^;slWZI|zc>1d$>E"
    "JP1@~l|)SeJqI<aMYRAv2~=i<OhpL*KMaMU%|uP4CWnXsKo^?cUQHSbNg|>oNh~A@rGzB1IIIRi4~HVwa3&E+L=wqCMiW8|hT=s<"
    "M7oHWE&xLghawh9M4T!{L?Q|RL<@%E1xcdBi-ZJ435BA?O?Fc&Mhb<Z#Z5+$X#+<Nhawh9M4XCh5|L;UND7AHg^1}e;v`82g5t!3"
    "07?plqMhC-k_iAy4~OD~NTNg=(j+1knE*@(g`$N_-wI6-iK2$IX1iEYC=*hM6cSDjha!foRH8&E5mK7~PYj15)=Z+tO`<jePz#3Q"
    "MMcDP5h?;v4VNC)OrpjmqKys+QVWLSMMcDP5ito<42I$jMO0)XNhknR35Mc@NvKZ%RSJgUg@~Ud6aZEaha!fICQ*`zB(mW&23He`"
    ";)X~>5|LCiNt6yTkx(Q8SPq9GhKwdr8_pzZGyz!+h+>A2C=qF+iq!yG3Wnl^QKmLiG+PLx8bw9F3|tI^B1J413&w)609^>98pTAv"
    "6kZ5Ka*d=U3SR~mnuP&i2O|DNC;(v#W}?j~B%<gf5n>C4qJ>OGk#Mm9V+mwpO=YAK8Dt8DqMeF`i-Z7W3}vFtL~@WxBohE;3WXun"
    "L`0J51ZNC|nvG<_MM9HI0B8z@qJ>OGk?<mE2ZG{+=um13quGp5q8ADPYYm2?g-}I8nvo<*0&E9@;>3dhZ4PK+Mno5igd(9xC<<-~"
    "Wuiqyg%<&D3T2|rM8ZWf0dNb2nngr~i$x{_aSDZ+jby?_LQ`@HWFkeRBGLqN3uU6sL}f^kOaOEWgdvScLJ?^bbqQsng@hNC0Co#y"
    "qJ@M-k~9kecMxYHh9p9XP$HTnB8db5cnoIZg-Ak^QA8vGc?^Y`g@lWQBom1MdI@EsMNOow0DB9hT9rhkA`@v7d<UW1#9;t^45V6x"
    "Or$0eX%PW_2PLkJ761SM00jU400"
)

#: ``FontSecondary``: u8g2_font_haxrcorp4089_tr, HaxrCorp 4089 (ASCII 32-126).
FONT_SECONDARY = _FONT_SECONDARY

#: ``FontKeyboard``: u8g2_font_profont11_mr, ProFont 11, 6 px per character (ASCII 32-127).
FONT_KEYBOARD = b85decode(
    "U;+aI0|WsA1O^KL{s;aD{{edgA_SHo2j2MkHvl0D-uMY=cQB^_A`IU6fh0?^B<B+VBM#p9;UpTQBpRe7X9Xk<-uRJlN;-~7r!j{B"
    "B@N#A;UVdwC7IGwP9_fC_+c%ogq5aD$zcE|3EudTw9YpGC<@;Ap|IMyjsPhN-uQvI+OduSDh%HE30YE_l3LCTD+}KE$!RudY0dyF"
    "3EuemBC25sEePKDx$PVQE(qTE`6TKDFAd)Ku{2D>G)%)Z1uzcY_~9u_BBe!2vS=qU3*Pt%+1hQ;VE{4=-uU4uOT)%NhXFGU-uU4u"
    "OEWpiqMZOV4c_=Ep_W9YK@4{oH4WbQ(LqUvI8Cx>CpHe=_~9uXqAbahEZPY-3*PwAK`mD66aY95-uU4uOR{Lnk}TQ@IS$_V;VDb9"
    "B#VYL+6g)e-uPKX9TRl|I}6_U8SR*;h9Lkv3EucgVRJhSJqzCW*#;dLbVdL^3EueOj_o7>KMdaZ;VDbQI+#-cKn~vc;VDa!rOOfz"
    "ISfG%-uMY&k|j}=3`&+{ISfJ&-uTfW%91P@qAbahAtyr%-uU4uOVYMzCqxk5_|YNCk}S!REXk4~Cq)k4_|ZX0(;-UJL5BfG4c_?C"
    "K}pjgO6xQLM-JZj;VDbfNXe2c+6hPz-uTfh$&xG?lq|`TEQbL}3*PwAK})+0It)q+-uOvrOO|BOPD>Bo_|YthDw&vMQ7wl7ObOoj"
    "(Y_8k3{4K+_|Yt}^jnf8Sq=kE5Z?IFERm8<N|t0vmcsx~58n9UDNC{>OR^-3b^=fi-uTfW%91P@qO?u}Q4iku;VDb9BulcSY0d#s"
    "5#IRGA<B|08KNx7k}QV-Qw`qu;VDbvImx1(08|Rz_|ZX2d#3<Z5Z?IFEXk5A$&xI|qMZO%5Z?IFEXk5AO0pzOa|!@g58n9EEXk5A"
    ">5C=HVE|YV-uTfh$)Y5zL|KyMFaTK&-uTfh$&xHe!n95SS_|Iz(LoKn4mu253f}k;G3~3409*{-_<=M|<1|j=G+hba_yM&abqHPy"
    "-uMY&5@k700AB~*`1#{7U<uy%fjH+U0AUW^_!);JOR^-g<S+nY4&M0D>JVi~mSoA06JreC_!*}xN#h}h0b~%~_(^FrBw3OrSv2G@"
    "0A&r{_!*}x8I*X)VE|?e-uNk6IHv6s0A~;0_!);JOR^-3hBTT0Xb;}_(drOoNtR?umcsyP3f}k$Ii@!51ZoQ2_z5|t_9g;r4Bq(B"
    "rb@O&wHyX)3Euc&wa1+RZ42J`*@h_Te}@5X4&M0L5=lz3Bula!25$`B_!*}x$&xJE32+bI_}PXiOR^+OhA2$|aSq=28HXfGvLuU!"
    "v;uMq-uT%PNlMZ>4RZ_L_!);Jo|7RbbPL}2328W{WgP}}4c_?KDp`^xktK%#b`9S6*(zC-WJ#D)0Cx)B_}P;Frz9tM4Bq(JN=aCW"
    "vK$6^4&M0LDp`^xSu~{41bPeJ_}K=ranNA^dkfz9!n83?n<D^x3EudTw7)|DeGA@r;<PzT8$$qo3Eub_m5R<0e+S<9`8NOn000F4"
    "{{R"
)

#: ``FontBigNumbers``: u8g2_font_profont22_tn, ProFont 22, 12 px per character: digits and ``*+,-./:``.
FONT_BIG_NUMBERS = b85decode(
    "5&#4Q1O)>G1q&1a{0{sO{r~^~00BH81ptT~Dif;6oCFFIB7}({BTOU`C<p*64XUV|1j^_^A%QXiEDx1TT!fGyGDgUVX~F<41}5wr"
    "7%mD#o;*aL5CH%$97{<&B@`)8q(G4ZMG6!tP^3VS0!0cGDG~rM8S02!%%B)ls*sr@BS;K6W2jW25onA6F%9a7oCJ!hQ2yva0WuNl"
    "h+NE|7*tH4xMB0zg90-b>WEy-pcqt4pg2*)3JxSzXapJ~05louh}^^tBUNaGm?1*O2oWUYK{0{C3>h^P>WCa392AHo;XnzA6&iuY"
    "2mm$}>WEy-92qANNeWTLXjW(h8Y2KV59){<9u$<_u-OTeBLFxV>WEy-pcqt)m<T~)%%B)lj98%&Xp8_k73zpw%%B)ljAo@oBta-{"
    "$QdI5It`?rJVc-nDguQF000001pog4"
)

#: ``FontBatteryPercent`` of Momentum, Unleashed and RogueMaster: u8g2_font_5x7_tr (ASCII 32-126).
FONT_BATTERY_PERCENT = b85decode(
    "UjPCE0|NsD1O*2G{|5gC009yLF9R$f1pvJPAqKIr87U$MTenG803!-5v8#rvhN=K03N5i)HP|4f1tkeIvB@Cz1_34sEU}9zRxt%9"
    "1(~-QC<k(}Q_TP=2y(HBsZszc2WzoO)oLpWEwRlg4w+E|EC*Y!QzZZ`1`M?s0WJnou^9m`2PCrxu?;W?bFr&j6#y{@bFoXZH8Kh`"
    "u~RXFSdIWQ3pBAA86=HlQUEjxG_j4U8Zm<eH3~Gb85(RPlL9shG_g||tSFNLHw!ee85zV3Vg?a73N*1(F{vn%0yzpau~Si|4Uz&n"
    "2WqhyaRfUEGq1CeDgitQYq3o=$RIrk9J3i2jQ~CgYq7~7gH!@P33IV)rVJARKnXOlQ&HVW0YM2gu~SiwDFZ?ZG_hH6q$o!MLkl#q"
    "Q&EEqVp0G^2{f@;(K!+TMGG{s85*n%G8h3y3pBAA8mtU5$N)zQG_g}rgEZ3sNC-5siE>OcNe6SWS+O-r3pB9@8Dx-wObSa1G_i>)"
    "Ntwz3Obj%!$smIaGRR;AO$juyiQ|Z708R)rv59M`GfxRLu~X5R6aY{PG_hGxj+8+LQ3^b-Q_);WqX1F~G_hGxj?@fO3N*1(F=bRH"
    "1yl!fv01STRR}b(iJnOTRtYq*iOwVy09Oe#v5Dq5VgOhQG_i>?Nfl)PSqO8nNmf|_S_(9=85zVj7y(-cbFmq*Ia~=Ov&kr<i~?N;"
    "bFrDt5ncsTxockr46zvjU<OjTi2-2<B(WP&sRCjPG_lDbgB9gS0AmLuv6~qPWC}E~2N|RhWg2A(B(YOzWS{_M2{f^-%9%j~X9+B?"
    "8!@Sj251U2vB@BV70m!?2y?N^NLB-C345>2uv8TQYYQ~7$smK2WGVw}2XnEJT?1_hB(X_pNEvPiB(Yi13~vY|u~Shd1#k&0uUS!!"
    "lmT%GEUz0;rVRpe2qdvtQG*O~2qdu^8Vv<>3N*3HAkGXj5_Jb8v596Hb_ZjzNmd1S2PCnHavXRFB(aG}su+0*EU$?&l_dar2qdu?"
    "u^a(=2y?MbN!B2I1+lR?eF}52$snqjA^?5|6uC<(0RR911pog4"
)
