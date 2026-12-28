[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration) [![pre-commit.ci status](https://results.pre-commit.ci/badge/github/stackia/ha-deye-dehumidifier/main.svg)](https://results.pre-commit.ci/latest/github/stackia/ha-deye-dehumidifier/main)

# Home Assistant Integration for Deye Dehumidifiers

This is a custom component for Home Assistant to integrate [Deye](https://deye.com/) dehumidifiers.

![screenshot](https://raw.githubusercontent.com/stackia/ha-deye-dehumidifier/main/screenshot.png)

## Installation

You can install using [HACS](https://hacs.xyz/).

1. Make sure you have correctly installed HACS.
2. Search `Deye Dehumidifier` in HACS.
3. Choose the region for the app where you registered. **China (Deye Smart)** uses your phone number and password. **International (Deye Home)** uses your email and password.

Existing accounts default to China and keep their IDs. Reauthentication and reconfiguration use the saved region. Add a separate account to use another region.

International support is experimental and requires a regional build of `libdeye`. The current 3.0.4 dependency offers only China. A user reported that the library smoke check passed login, forced token refresh and device listing on a live international account with zero devices. Home Assistant setup was tested offline. Device compatibility (including A10), MQTT and control remain unverified with real international devices.

![hacs-guide](https://raw.githubusercontent.com/stackia/ha-deye-dehumidifier/main/hacs-guide.png)

## Supported Models

See <https://github.com/stackia/libdeye#libdeye>.
