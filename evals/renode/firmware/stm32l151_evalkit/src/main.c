#include <stddef.h>
#include <stdint.h>

/* --------------------------------------------------------------------------
 * STM32L151 USART1 registers (Renode stm32l151.repl: 0x40013800)
 * -------------------------------------------------------------------------- */
typedef struct {
    volatile uint32_t SR;
    volatile uint32_t DR;
    volatile uint32_t BRR;
    volatile uint32_t CR1;
    volatile uint32_t CR2;
    volatile uint32_t CR3;
} USART_TypeDef;

#define USART1       ((USART_TypeDef *)0x40013800u)
#define USART_SR_RXNE (1u << 5)
#define USART_SR_TXE  (1u << 7)
#define USART_CR1_RE  (1u << 2)
#define USART_CR1_TE  (1u << 3)
#define USART_CR1_UE  (1u << 13)

/* --------------------------------------------------------------------------
 * Minimal FreeRTOS-compatible kernel structures for GDB/DWARF inspection
 * (matches src/mcp_server/freertos_inspector.py field layout).
 * -------------------------------------------------------------------------- */
typedef struct xLIST_ITEM {
    uint32_t xItemValue;
    struct xLIST_ITEM *pxNext;
    struct xLIST_ITEM *pxPrevious;
    void *pvOwner;
} ListItem_t;

typedef struct xMINI_LIST_ITEM {
    uint32_t xItemValue;
    struct xLIST_ITEM *xNext;
    struct xLIST_ITEM *xPrevious;
} MiniListItem_t;

typedef struct xLIST {
    uint32_t uxNumberOfItems;
    ListItem_t *pxIndex;
    MiniListItem_t xListEnd;
} List_t;

typedef struct tskTaskControlBlock {
    volatile uint32_t *pxTopOfStack;
    uint32_t *pxStack;
    char pcTaskName[16];
    uint32_t uxPriority;
} TCB_t;

static uint32_t g_stack_sensor[64];
static uint32_t g_stack_comm[64];
static uint32_t g_stack_idle[64];

static TCB_t g_tcb_sensor;
static TCB_t g_tcb_comm;
static TCB_t g_tcb_idle;

static ListItem_t g_item_sensor;
static ListItem_t g_item_comm;
static ListItem_t g_item_idle;

__attribute__((used)) TCB_t *volatile pxCurrentTCB = &g_tcb_sensor;
__attribute__((used)) volatile uint32_t uxCurrentNumberOfTasks = 3u;
__attribute__((used)) volatile uint32_t configMAX_PRIORITIES = 4u;
__attribute__((used)) volatile uint32_t configTOTAL_HEAP_SIZE = 16384u;

__attribute__((used)) List_t pxReadyTasksLists[4];
__attribute__((used)) List_t xDelayedTaskList1;
__attribute__((used)) List_t xDelayedTaskList2;
__attribute__((used)) List_t xSuspendedTaskList;
__attribute__((used)) List_t xTasksWaitingTermination;

__attribute__((used)) volatile uint32_t xFreeBytesRemaining = 10240u;
__attribute__((used)) volatile uint32_t xMinimumEverFreeBytesRemaining = 8192u;

volatile uint32_t g_rx_count = 0u;
volatile uint32_t g_fault_trigger = 0u;

static void copy_name(char *dst, const char *src, size_t max_len)
{
    size_t i = 0;
    while (i + 1u < max_len && src[i] != '\0') {
        dst[i] = src[i];
        i++;
    }
    dst[i] = '\0';
}

static void list_init(List_t *list)
{
    list->uxNumberOfItems = 0u;
    list->pxIndex = (ListItem_t *)&list->xListEnd;
    list->xListEnd.xItemValue = 0xFFFFFFFFu;
    list->xListEnd.xNext = (ListItem_t *)&list->xListEnd;
    list->xListEnd.xPrevious = (ListItem_t *)&list->xListEnd;
}

static void list_insert_single(List_t *list, ListItem_t *item, void *owner)
{
    item->xItemValue = 0u;
    item->pvOwner = owner;
    item->pxNext = (ListItem_t *)&list->xListEnd;
    item->pxPrevious = (ListItem_t *)&list->xListEnd;
    list->xListEnd.xNext = item;
    list->xListEnd.xPrevious = item;
    list->uxNumberOfItems = 1u;
}

static void init_rtos_state(void)
{
    for (uint32_t i = 0; i < 4u; i++) {
        list_init(&pxReadyTasksLists[i]);
    }
    list_init(&xDelayedTaskList1);
    list_init(&xDelayedTaskList2);
    list_init(&xSuspendedTaskList);
    list_init(&xTasksWaitingTermination);

    copy_name(g_tcb_sensor.pcTaskName, "sensor_task", sizeof(g_tcb_sensor.pcTaskName));
    g_tcb_sensor.uxPriority = 2u;
    g_tcb_sensor.pxStack = g_stack_sensor;
    g_tcb_sensor.pxTopOfStack = &g_stack_sensor[40];

    copy_name(g_tcb_comm.pcTaskName, "comm_task", sizeof(g_tcb_comm.pcTaskName));
    g_tcb_comm.uxPriority = 1u;
    g_tcb_comm.pxStack = g_stack_comm;
    g_tcb_comm.pxTopOfStack = &g_stack_comm[48];

    copy_name(g_tcb_idle.pcTaskName, "idle_task", sizeof(g_tcb_idle.pcTaskName));
    g_tcb_idle.uxPriority = 0u;
    g_tcb_idle.pxStack = g_stack_idle;
    g_tcb_idle.pxTopOfStack = &g_stack_idle[56];

    list_insert_single(&pxReadyTasksLists[2], &g_item_sensor, &g_tcb_sensor);
    list_insert_single(&pxReadyTasksLists[0], &g_item_idle, &g_tcb_idle);
    list_insert_single(&xDelayedTaskList1, &g_item_comm, &g_tcb_comm);

    pxCurrentTCB = &g_tcb_sensor;
    uxCurrentNumberOfTasks = 3u;
    xFreeBytesRemaining = configTOTAL_HEAP_SIZE - 6144u;
    xMinimumEverFreeBytesRemaining = configTOTAL_HEAP_SIZE - 8192u;
}

/* --------------------------------------------------------------------------
 * UART helpers
 * -------------------------------------------------------------------------- */
static void usart1_init(void)
{
    USART1->BRR = 0x008Bu; /* 115200 @ 16 MHz */
    USART1->CR1 = USART_CR1_UE | USART_CR1_TE | USART_CR1_RE;
}

static void usart1_putc(char c)
{
    while ((USART1->SR & USART_SR_TXE) == 0u) {
    }
    USART1->DR = (uint32_t)(uint8_t)c;
}

static void usart1_puts(const char *s)
{
    while (*s != '\0') {
        usart1_putc(*s++);
    }
}

static int str_eq(const char *a, const char *b)
{
    while (*a && *b) {
        if (*a != *b) {
            return 0;
        }
        a++;
        b++;
    }
    return *a == *b;
}

/* --------------------------------------------------------------------------
 * Fault handler + deliberate UNDEFINSTR fault site
 * -------------------------------------------------------------------------- */
void HardFault_Handler(void)
{
    while (1) {
    }
}

__attribute__((noinline))
static void trigger_undef_fault(void)
{
    /* Permanently undefined Thumb instruction -> UsageFault (UNDEFINSTR) escalated to HardFault. */
    __asm__ volatile(".hword 0xde00");
}

static void handle_command(const char *line)
{
    if (str_eq(line, "PING")) {
        usart1_puts("PONG\r\n");
    } else if (str_eq(line, "STATUS")) {
        usart1_puts("OK tasks=3\r\n");
    } else if (str_eq(line, "FAULT")) {
        usart1_puts("FAULTING\r\n");
        trigger_undef_fault();
    } else if (line[0] != '\0') {
        usart1_puts("ERR\r\n");
    }
}

int main(void)
{
    init_rtos_state();
    usart1_init();
    usart1_puts("BOOT\r\n");

    char line[32];
    size_t pos = 0u;

    while (1) {
        if (g_fault_trigger != 0u) {
            trigger_undef_fault();
        }
        if ((USART1->SR & USART_SR_RXNE) != 0u) {
            char c = (char)(USART1->DR & 0xFFu);
            g_rx_count++;
            if (c == '\r' || c == '\n') {
                if (pos > 0u) {
                    line[pos] = '\0';
                    handle_command(line);
                    pos = 0u;
                }
            } else if (pos + 1u < sizeof(line)) {
                line[pos++] = c;
            }
        }
    }
}
