#pragma once
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <stdint.h>
#include <stdbool.h>
#include <math.h>
#include <m-core.h>
#ifndef _ATTRIBUTE
#define _ATTRIBUTE(a) __attribute__(a)
#endif
#include "core/common_defines.h"
#include "core/string.h"
#define furi_crash(...) abort()
#define furi_check(x, ...) do{ if(!(x)) { fprintf(stderr,"furi_check %s:%d %s\n",__FILE__,__LINE__,#x); abort(); } }while(0)
#define furi_assert furi_check
#define FURI_LOG_W(...)
#define FURI_LOG_E(...)
#define FURI_LOG_D(...)
#define FURI_LOG_I(...)
typedef enum {FuriStatusOk=0} FuriStatus;
#define FuriWaitForever 0xFFFFFFFFU
typedef struct FuriMutex FuriMutex; typedef enum {FuriMutexTypeNormal,FuriMutexTypeRecursive} FuriMutexType;
static inline FuriMutex* furi_mutex_alloc(FuriMutexType t){(void)t;return (FuriMutex*)1;}
static inline void furi_mutex_free(FuriMutex*m){(void)m;}
static inline FuriStatus furi_mutex_acquire(FuriMutex*m,uint32_t t){(void)m;(void)t;return 0;}
static inline FuriStatus furi_mutex_release(FuriMutex*m){(void)m;return 0;}
typedef struct FuriTimer FuriTimer; typedef void (*FuriTimerCallback)(void*); typedef enum{FuriTimerTypeOnce,FuriTimerTypePeriodic} FuriTimerType;
static inline FuriTimer* furi_timer_alloc(FuriTimerCallback c,FuriTimerType t,void*x){(void)c;(void)t;(void)x;return (FuriTimer*)1;}
static inline void furi_timer_free(FuriTimer*t){(void)t;}
static inline FuriStatus furi_timer_start(FuriTimer*t,uint32_t n){(void)t;(void)n;return 0;}
static inline FuriStatus furi_timer_stop(FuriTimer*t){(void)t;return 0;}
static inline uint32_t furi_kernel_get_tick_frequency(void){return 1000;}
static inline uint32_t furi_ms_to_ticks(uint32_t t){return t;}
static inline uint32_t furi_get_tick(void){return 0;}
static inline void* furi_record_open(const char*n){(void)n;return (void*)1;}
static inline void furi_record_close(const char*n){(void)n;}
typedef struct FuriPubSub FuriPubSub;
#ifdef __linux__
static inline void* aligned_dummy(void){return 0;}
#endif
#define malloc(n) calloc(1,(n)) /* the firmware heap returns zeroed memory */
