# Wiring

The output is a **dry contact for low voltage and low current**, for example a gate controller input, a siren trigger input or a lamp driver on a low-voltage circuit. Suggested rating for the reference relay module: 30 V DC, 1 A. Use the rating printed on your relay, never more.

**Do not connect mains voltage to this device.** The product is not for life-safety functions.

```
ESP32 GPIO26 ---- relay module IN        (active high by default, see pins::kRelayActiveHigh)
ESP32 3V3/5V ---- relay module VCC       (match the module, many need 5 V)
ESP32 GND ------- relay module GND
                  relay COM / NO / NC --- the low-voltage input you are switching
Button (GPIO0 to GND), optional status LED on GPIO2
```

Pins live in `src/config/config.h`.

## Higher loads

For anything above the contact rating, add a stage between the dry contact and the load. You choose and install it.

- **Transistor stage (DC loads):** drive a logic-level N-MOSFET or a transistor from the dry contact or the GPIO, with a flyback diode across inductive loads. The load supply is separate from the ESP32 supply.
- **Extra relay or contactor:** use the dry contact to switch the coil of a relay rated for the load. Coil supply and diode as above. Mains work must be done by a qualified person under local rules.

## Fail-safe

Choose what the output does on power loss, boot, watchdog reset and loss of connection (the fail-safe state, default off). For a door lock, "off" may mean locked or unlocked depending on the lock wiring. You decide fail-open or fail-secure per local code. The platform refuses actions on a device that has no fail-safe state set.

Active-low relay boards: the output pin is written to the safe level before it becomes an output, but some boards pulse while the ESP32 boots. Test the load with the unit power cycled.
