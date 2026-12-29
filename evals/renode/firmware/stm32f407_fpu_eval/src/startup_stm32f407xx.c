#include <stdint.h>

extern uint32_t _estack;
extern uint32_t _etext;
extern uint32_t _sdata;
extern uint32_t _edata;
extern uint32_t _sbss;
extern uint32_t _ebss;

int main(void);
void Reset_Handler(void);
void Default_Handler(void);

void NMI_Handler(void) __attribute__((weak, alias("Default_Handler")));
void HardFault_Handler(void) __attribute__((weak, alias("Default_Handler")));
void MemManage_Handler(void) __attribute__((weak, alias("Default_Handler")));
void BusFault_Handler(void) __attribute__((weak, alias("Default_Handler")));
void UsageFault_Handler(void) __attribute__((weak, alias("Default_Handler")));
void SVC_Handler(void) __attribute__((weak, alias("Default_Handler")));
void DebugMon_Handler(void) __attribute__((weak, alias("Default_Handler")));
void PendSV_Handler(void) __attribute__((weak, alias("Default_Handler")));
void SysTick_Handler(void) __attribute__((weak, alias("Default_Handler")));
void EXTI0_IRQHandler(void) __attribute__((weak, alias("Default_Handler")));

/* Cortex-M4F vector table through EXTI0 (IRQ #6, vector index 22). */
__attribute__((section(".isr_vector")))
void (*const vector_table[])(void) = {
    (void (*)(void))(&_estack),
    Reset_Handler,
    NMI_Handler,
    HardFault_Handler,
    MemManage_Handler,
    BusFault_Handler,
    UsageFault_Handler,
    0,
    0,
    0,
    0,
    SVC_Handler,
    DebugMon_Handler,
    0,
    PendSV_Handler,
    SysTick_Handler,
    Default_Handler, /* IRQ 0: WWDG */
    Default_Handler, /* IRQ 1: PVD */
    Default_Handler, /* IRQ 2: TAMP_STAMP */
    Default_Handler, /* IRQ 3: RTC_WKUP */
    Default_Handler, /* IRQ 4: FLASH */
    Default_Handler, /* IRQ 5: RCC */
    EXTI0_IRQHandler, /* IRQ 6: EXTI0 */
};

void Reset_Handler(void)
{
    /* Enable CP10 and CP11 full access (hardware single-precision FPU) before C code runs. */
    volatile uint32_t *const scb_cpacr = (volatile uint32_t *)0xE000ED88u;
    *scb_cpacr |= (0xFu << 20);
    __asm__ volatile ("dsb\nisb" ::: "memory");

    uint32_t *src = &_etext;
    uint32_t *dst = &_sdata;
    while (dst < &_edata) {
        *dst++ = *src++;
    }

    dst = &_sbss;
    while (dst < &_ebss) {
        *dst++ = 0u;
    }

    (void)main();

    while (1) {
    }
}

void Default_Handler(void)
{
    while (1) {
    }
}
