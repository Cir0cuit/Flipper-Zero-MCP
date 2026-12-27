#include <gui/canvas_i.h>
#include <gui/view_i.h>
#include <gui/elements.h>
#include <gui/modules/text_input.h>
#include <gui/modules/byte_input.h>
#include <gui/modules/number_input.h>
#include <gui/modules/submenu.h>
#include <gui/modules/variable_item_list.h>
#include <gui/modules/popup.h>
#include <gui/modules/dialog_ex.h>
#ifdef HAVE_MENU
#include <gui/modules/menu.h>
#endif
#include <furi_hal.h>
#include <toolbox/compress.h>
#ifdef FORK_NS
#include FORK_SETTINGS
#include FORK_PACKS
#endif
struct CompressIcon{int x;};
CompressIcon* compress_icon_alloc(size_t n){(void)n;return malloc(4);} void compress_icon_free(CompressIcon*i){free(i);}
void compress_icon_decode(CompressIcon*i,const uint8_t*d,uint8_t**o){(void)i;*o=(uint8_t*)d+1;}
static int handorient;
bool furi_hal_rtc_is_flag_set(FuriHalRtcFlag f){(void)f;return handorient;}
void furi_hal_rtc_get_datetime(DateTime*d){memset(d,0,sizeof *d);}
uint8_t furi_hal_power_get_pct(void){return 50;} bool furi_hal_power_is_charging(void){return 0;} bool furi_hal_power_is_charging_done(void){return 0;} bool furi_hal_power_is_otg_enabled(void){return 0;}
const char* furi_hal_version_get_name_ptr(void){return "Fake";}
static const u8x8_display_info_t di={.tile_width=16,.tile_height=8,.flipmode_x_offset=4,.pixel_width=128,.pixel_height=64};
static uint8_t disp(u8x8_t*u,uint8_t m,uint8_t a,void*p){(void)a;(void)p; if(m==U8X8_MSG_DISPLAY_SETUP_MEMORY) u8x8_d_helper_display_setup_memory(u,&di); return 1;}
uint8_t u8x8_hw_spi_stm32(u8x8_t*u,uint8_t m,uint8_t a,void*p){(void)u;(void)m;(void)a;(void)p;return 1;}
uint8_t u8g2_gpio_and_delay_stm32(u8x8_t*u,uint8_t m,uint8_t a,void*p){(void)u;(void)m;(void)a;(void)p;return 1;}
void u8g2_Setup_st756x_flipper(u8g2_t*g,const u8g2_cb_t*r,u8x8_msg_cb b,u8x8_msg_cb c){uint8_t h;u8g2_SetupDisplay(g,disp,u8x8_cad_001,b,c);uint8_t*buf=u8g2_m_16_8_f(&h);u8g2_SetupBuffer(g,buf,h,u8g2_ll_hvline_vertical_top_lsb,r);}
static Canvas*cv;
#ifdef FORK_NS
FakeSettings FORK_NS; static AssetPacks ap; AssetPacks* asset_packs=&ap;
void h_dark(int d){FORK_NS.dark_mode=d;}
#else
void h_dark(int d){(void)d;}
#endif
void h_init(void){ if(!cv) cv=canvas_init(); }
void h_clear(void){canvas_reset(cv);canvas_clear(cv);} // like gui_redraw
void h_left(int l){handorient=l;}
const uint8_t* h_fb(void){return u8g2_GetBufferPtr(&cv->fb);}
void h_begin(int orient){canvas_reset(cv);canvas_set_orientation(cv,orient);canvas_frame_set(cv,0,0,(orient<2)?128:64,(orient<2)?64:128);}
void h_frame(int y,int h){canvas_frame_set(cv,0,y,128,h);}
void h_str(int font,int x,int y,int color,const char*s){canvas_set_font(cv,font);canvas_set_color(cv,color);canvas_draw_str(cv,x,y,s);}
void h_box(int x,int y,int w,int h){elements_slightly_rounded_box(cv,x,y,w,h);}
int h_width(int font,const char*s){canvas_set_font(cv,font);return canvas_string_width(cv,s);}
void h_btn(int which,const char*s){canvas_set_font(cv,FontSecondary); if(which==0)elements_button_left(cv,s);else if(which==1)elements_button_center(cv,s);else elements_button_right(cv,s);}
void h_draw(View*v){ if(v->draw_callback){ void*m=NULL; m=view_get_model(v); v->draw_callback(cv,m); view_commit_model(v,false);} }
int h_input(View*v,int key,int type){InputEvent e={0};e.key=key;e.type=type;return v->input_callback?v->input_callback(&e,v->context):0;}
int fired; static void cb(void*c){(void)c;fired++;} static void ncb(void*c,int32_t n){(void)c;(void)n;fired++;}
static char tbuf[512]; static uint8_t bbuf[128];
char* h_tbuf(void){return tbuf;} uint8_t* h_bbuf(void){return bbuf;} int h_fired(void){return fired;}
View* h_text_input(const char*header,const char*init,int size,int clear){static TextInput*t; t=text_input_alloc(); fired=0; strcpy(tbuf,init); text_input_set_header_text(t,header); text_input_set_result_callback(t,cb,NULL,tbuf,size,clear); return text_input_get_view(t);}
View* h_byte_input(const char*header,int n){static ByteInput*t; t=byte_input_alloc(); fired=0; byte_input_set_header_text(t,header); byte_input_set_result_callback(t,cb,NULL,NULL,bbuf,n); return byte_input_get_view(t);}
static int32_t lastnum; static void ncb2(void*c,int32_t n){(void)c;lastnum=n;fired++;} int h_num(void){return lastnum;}
View* h_number_input(const char*header,int cur,int min,int max){NumberInput*t=number_input_alloc(); fired=0;(void)ncb; number_input_set_header_text(t,header); number_input_set_result_callback(t,ncb2,NULL,cur,min,max); return number_input_get_view(t);}
View* h_submenu(const char*header,const char**items,int n,int sel){Submenu*s=submenu_alloc(); if(header&&*header)submenu_set_header(s,header); for(int i=0;i<n;i++)submenu_add_item(s,items[i],i,NULL,NULL); submenu_set_selected_item(s,sel); return submenu_get_view(s);}
View* h_vil(const char**items,const char**vals,int n,int sel){VariableItemList*l=variable_item_list_alloc(); for(int i=0;i<n;i++){VariableItem*it=variable_item_list_add(l,items[i],vals[i][0]?3:0,NULL,NULL); if(vals[i][0]){variable_item_set_current_value_index(it,1);variable_item_set_current_value_text(it,vals[i]);}} variable_item_list_set_selected_item(l,sel); return variable_item_list_get_view(l);}
View* h_popup(const char*h,int hx,int hy,const char*t,int tx,int ty){Popup*p=popup_alloc(); popup_set_header(p,h,hx,hy,AlignCenter,AlignCenter); popup_set_text(p,t,tx,ty,AlignCenter,AlignCenter); return popup_get_view(p);}
View* h_dialog(const char*h,const char*t,const char*l,const char*c,const char*r){DialogEx*d=dialog_ex_alloc(); dialog_ex_set_header(d,h,64,3,AlignCenter,AlignTop); dialog_ex_set_text(d,t,64,32,AlignCenter,AlignCenter); if(*l)dialog_ex_set_left_button_text(d,l); if(*c)dialog_ex_set_center_button_text(d,c); if(*r)dialog_ex_set_right_button_text(d,r); return dialog_ex_get_view(d);}
#ifdef HAVE_MENU
extern const Icon A_Plugins_14;
View* h_menu(const char**items,int n,int sel){Menu*m=menu_alloc(); for(int i=0;i<n;i++)menu_add_item(m,items[i],&A_Plugins_14,i,NULL,NULL); menu_set_selected_item(m,sel); return menu_get_view(m);}
#endif
