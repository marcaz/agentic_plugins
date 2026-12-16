# firmware-pio

Firmware help for microcontroller projects built with [PlatformIO](https://platformio.org): ESP32, ESP8266, STM32,
RP2040 and AVR, with the Arduino or ESP-IDF frameworks.

| Part | What |
|---|---|
| `skills/platformio` | Reference for `platformio.ini` environments, build flags, library dependencies, `pio run/test/upload/device monitor/debug` and Unity tests, with Windows COM-port notes. |
| `agents/firmware-engineer` | A firmware subagent. It asks for the MCU, framework and peripherals before writing code, then sets up the project, drivers, RTOS tasks and tests. |

Flashing, erasing, debugging and opening a serial monitor always need your yes first. Building and native tests
don't.

## Install

```text
/plugin install firmware-pio@agentic-plugins
```

You need the PlatformIO CLI:

```powershell
uv tool install platformio
```

Adapted from [o2scale/electronics-agent-kit](https://github.com/o2scale/electronics-agent-kit) (MIT). See
[UPSTREAM.md](UPSTREAM.md).
