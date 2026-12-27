#pragma once
#include <gui/canvas.h>
#include <gui/icon.h>
typedef struct { const uint8_t* fonts[16]; const CanvasFontParameters* font_params[16]; } AssetPacks;
extern AssetPacks* asset_packs;
static inline const Icon* asset_packs_swap_icon(const Icon* i){return i;}
