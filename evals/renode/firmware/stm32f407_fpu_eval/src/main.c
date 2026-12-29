#include <stdint.h>

/* --------------------------------------------------------------------------
 * STM32F407 minimal register definitions (RM0090 / Renode stm32f4.repl)
 * -------------------------------------------------------------------------- */
#define RCC_AHB1ENR   (*(volatile uint32_t *)0x40023830u)
#define GPIOA_MODER   (*(volatile uint32_t *)0x40020000u)
#define GPIOA_IDR     (*(volatile uint32_t *)0x40020010u)

#define EXTI_IMR      (*(volatile uint32_t *)0x40013C00u)
#define EXTI_RTSR     (*(volatile uint32_t *)0x40013C08u)
#define EXTI_PR       (*(volatile uint32_t *)0x40013C14u)

#define NVIC_ISER0    (*(volatile uint32_t *)0xE000E100u)
#define SCB_CCR       (*(volatile uint32_t *)0xE000ED14u)

#define EXTI0_IRQn    6u

/* Observable globals inspected by GDB / Renode eval scenarios. */
volatile float g_fpu_a = 3.5f;
volatile float g_fpu_b = 4.0f;
volatile float g_fpu_result = 0.0f;
volatile uint32_t g_stimulus_count = 0u;
volatile uint32_t g_exti_count = 0u;
volatile uint32_t g_fault_trigger = 0u;
volatile int32_t g_divisor = 0;
volatile int32_t g_quotient = 0;

void HardFault_Handler(void)
{
    while (1) {
        __asm__ volatile ("nop");
    }
}

void EXTI0_IRQHandler(void)
{
    EXTI_PR = 1u;
    g_exti_count = g_exti_count + 1u;
    g_stimulus_count = g_stimulus_count + 1u;
}

__attribute__((noinline))
static float compute_fpu_sample(float a, float b)
{
    return (a * b) + 0.5f;
}

__attribute__((noinline))
static void compute_fpu_and_fault(void)
{
    /* Execute live VFP instructions immediately before trapping so CONTROL.FPCA == 1
     * and the Cortex-M4F hardware stacks an extended 26-word FPU exception frame. */
    volatile float scaled = compute_fpu_sample(g_fpu_a, g_fpu_b) + 1.0f;
    g_fpu_result = scaled;
    g_quotient = 100 / g_divisor;
}

static void init_gpio_stimulus(void)
{
    /* Enable GPIOA clock, keep PA0 as input, and unmask EXTI0 rising-edge IRQ. */
    RCC_AHB1ENR |= 1u;
    GPIOA_MODER &= ~3u;
    EXTI_IMR |= 1u;
    EXTI_RTSR |= 1u;
    NVIC_ISER0 = (1u << EXTI0_IRQn);
}

int main(void)
{
    /* Enable DIV_0_TRP so integer division by zero escalates cleanly to HardFault. */
    SCB_CCR |= (1u << 4);
    init_gpio_stimulus();

    g_fpu_result = compute_fpu_sample(g_fpu_a, g_fpu_b);

    uint32_t prev_pa0 = 0u;
    for (;;) {
        uint32_t pa0 = GPIOA_IDR & 1u;
        if (pa0 != 0u && prev_pa0 == 0u && g_exti_count == 0u) {
            g_stimulus_count = g_stimulus_count + 1u;
        }
        prev_pa0 = pa0;

        if (g_fault_trigger != 0u) {
            compute_fpu_and_fault();
        }
        __asm__ volatile ("nop");
    }
}
