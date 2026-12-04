/*
  ESP32 + Arduino + FreeRTOS +FastLED -- Precise cross-board sync on a shared rising edge

  Overview:
  - A rising edge on INPUT_PIN triggers a GPIO ISR.
  - The ISR arms a one-shot hardware timer for ACTION_DELAY_US microseconds.
  - When the timer expires, its ISR notifies a high-priority task.
  - The task:
              - performs FastLED.show() (never from an ISR), 
              - then turns the LED off after FLASH_MS,
              - then goes to deep sleep for TIME_TO_SLEEP seconds.

  Why:
  - Replaces loop() polling with deterministic timing.
  - Start time is aligned across boards because ACTION_DELAY_US is identical.
  - Jitter sources are limited to ISR latency and task scheduling; both are small with a high-priority task.

  Notes:
  - Simple 5 ms debounce in the GPIO ISR.
  - No heavy work in ISRs; FastLED access is isolated in the task.
  - FastLED brightness and color are configured in setup().

  Test setup example:
  - Function generator: ~0.3 Hz, 3.3 V amplitude, 1.65 V offset, ~1% duty, two channels in phase.
  - Each rising edge lights the LED in COLOR_ON for FLASH_MS (default 400 ms) after ACTION_DELAY_US (default 2000 µs).

  Copyright (c) 2025 Yacine Zemali and ICube Laboratory
*/


#include <FastLED.h>

////////////////////
// Configuration
////////////////////
static constexpr int INPUT_PIN    = 21;     // Rising-edge input (SYNC)
static constexpr int LED_PIN      = 0;      // WS2812B data pin
static constexpr int NUM_LEDS     = 1;
static constexpr uint8_t BRIGHT   = 64;
static constexpr CRGB COLOR_ON    = CRGB::Red;
static constexpr uint16_t FLASH_MS = 400;   // On duration
// Delay between edge arrival and the action (identical on all boards)
static constexpr uint32_t ACTION_DELAY_US = 2000; // 2 ms after the edge

static constexpr uint32_t uS_TO_S_FACTOR = 1000000;  // Conversion factor for micro seconds to seconds
static constexpr int TIME_TO_SLEEP  = 1;        // Time ESP32 will go to sleep (in seconds)

CRGB leds[NUM_LEDS];

////////////////////
// Synchronization
////////////////////
hw_timer_t* timer0 = nullptr;        // Hardware timer (ticks in µs)
TaskHandle_t ledTaskHandle = nullptr;

volatile uint32_t lastIsrUs = 0;     // simple debounce

// ISR triggered by rising edge
void IRAM_ATTR onRise() {
  uint32_t now = micros();
  if (now - lastIsrUs <= 5000) return; // ~5 ms debounce
  lastIsrUs = now;

  // ESP32 Arduino Core 3.x -- arm a one-shot after ACTION_DELAY_US (1 MHz timer)
  timerWrite(timer0, 0);                       // reset counter to 0
  timerAlarm(timer0, ACTION_DELAY_US, false, 0);  // one-shot
}

// Timer ISR (DO NOT DO HEAVY WORK HERE)
void IRAM_ATTR onTimer() {
  BaseType_t xHigherPriorityTaskWoken = pdFALSE;
  vTaskNotifyGiveFromISR(ledTaskHandle, &xHigherPriorityTaskWoken);
  if (xHigherPriorityTaskWoken) {
    portYIELD_FROM_ISR();
  }
}

// Dedicated task for FastLED action (high priority, low latency)
void ledTask(void* /*pv*/) {
  for (;;) {
    // Wait for timer notification (edge → Δt → here)
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);

    // Turn on (start quasi-simultaneous across all boards)
    leds[0] = COLOR_ON;
    FastLED.show();

    // Turn off after FLASH_MS (non-blocking for other tasks)
    vTaskDelay(pdMS_TO_TICKS(FLASH_MS));
    leds[0] = CRGB::Black;
    FastLED.show();

    esp_sleep_enable_timer_wakeup(TIME_TO_SLEEP * uS_TO_S_FACTOR);
    esp_deep_sleep_start();
  }
}

void setup() {

  // Rising-edge input: sensor/button to 3V3 -> internal pull-down
  pinMode(INPUT_PIN, INPUT_PULLDOWN);
  attachInterrupt(digitalPinToInterrupt(INPUT_PIN), onRise, RISING);

  // FastLED
  FastLED.addLeds<WS2812B, LED_PIN, GRB>(leds, NUM_LEDS).setCorrection(TypicalLEDStrip);
  FastLED.setBrightness(BRIGHT);
  fill_solid(leds, NUM_LEDS, CRGB::Black);
  FastLED.show();

  // High-priority, pinned LED task (reduces scheduling latency)
  xTaskCreatePinnedToCore(
    ledTask,
    "LedTask",
    4096,
    nullptr,
    configMAX_PRIORITIES - 2, // high priority
    &ledTaskHandle,
    APP_CPU_NUM                // pin to application core
  );

  // timer 1Mhz resolution
  timer0 = timerBegin(1000000);
  timerAttachInterrupt(timer0, &onTimer); //attach callback
  // No arming here: it will be armed by the GPIO ISR on each edge
}

void loop() {
}