#pragma once
#include <stdbool.h>
#include <stdint.h>
typedef struct { bool dark_mode; bool scroll_marquee; bool popup_overlay; } FakeSettings;
extern FakeSettings momentum_settings;
