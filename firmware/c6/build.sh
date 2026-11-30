#!/bin/sh
# Builds the Wi-Fi chip's firmware into firmware/c6/build, in the ESP-IDF image the release names (v6.0.2), as
# root: esp_hosted sends SDIO frames above the 4092 bytes IDF's sdio_slave allows, and its own tool lifts that
# limit in the IDF tree itself (the bench's images were built so).
set -e
cd "$(dirname "$0")"
idf.py reconfigure > /dev/null # fetches esp_hosted, which brings the tool
python managed_components/espressif__esp_hosted/tools/eh.py patch-idf --idf-path "$IDF_PATH"
idf.py ${EXTRA_DEFAULTS:+-D "SDKCONFIG_DEFAULTS=sdkconfig.defaults;$EXTRA_DEFAULTS"} build
