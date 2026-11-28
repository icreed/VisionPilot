# Build and flash

Requirements: [PlatformIO](https://platformio.org/) and an ESP32 dev board.

1. Put your CA certificates (PEM) in `src/config/ca_cert.h`: `kBrokerCaPem` for the MQTT broker and `kApiCaPem` for the API. The firmware refuses to connect while they are empty.
2. Set the API base URL for the claim: add `-DVP_API_BASE=\"https://api.example.com\"` to `build_flags` in `platformio.ini`.
3. Build and flash: `pio run -t upload`, then `pio device monitor` to read the setup code.
4. Continue with [provisioning.md](provisioning.md).

The first image goes over USB. Production units should use secure boot v2 and flash encryption (see SECURITY.md). Those are documented, not configured here.

## OTA status

Not usable yet. The acceptance policy is implemented and tested (kill flag, idle and safe, anti-rollback counter, size, signed manifest gate, image hash). The Ed25519 verifier and the download and rollback loop are not. The default verifier refuses every image, so no unsigned image can be installed.

## Host tests

```sh
make firmware-test
```

Needs `g++` only. See the README.
