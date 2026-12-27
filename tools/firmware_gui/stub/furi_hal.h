#pragma once
#include <furi.h>
typedef enum { FuriHalRtcFlagHandOrient = (1<<4) } FuriHalRtcFlag;
bool furi_hal_rtc_is_flag_set(FuriHalRtcFlag f);
typedef struct {uint8_t hour,minute,second,day,month;uint16_t year;uint8_t weekday;} DateTime;
void furi_hal_rtc_get_datetime(DateTime*);
uint8_t furi_hal_power_get_pct(void);
bool furi_hal_power_is_charging(void); bool furi_hal_power_is_charging_done(void); bool furi_hal_power_is_otg_enabled(void);
const char* furi_hal_version_get_name_ptr(void);
