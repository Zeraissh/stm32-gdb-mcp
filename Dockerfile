FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md README.zh-CN.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir .

ENV STM32_GDB_MCP_COMPACT=1
ENV STM32_GDB_MCP_FLIGHT_LOG=0

ENTRYPOINT ["stm32-gdb-mcp"]
