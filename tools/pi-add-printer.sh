#!/bin/sh
# Run on the Raspberry Pi after plugging in the Helett H30C Lite (USB).
# Adds the raw CUPS queue "helett" that awb's Print button sends TSPL to.
# No sudo needed: the user just has to be in the lpadmin group.
# One-time CUPS setting (already done on the Pi): cupsctl --share-printers  (LAN-only, Allow @LOCAL)
set -e
PATH=$PATH:/usr/sbin
uri=$(lpinfo --include-schemes usb -v | awk '{print $2}' | grep -viE 'epson|hp|canon|brother' | head -1)
if [ -z "$uri" ]; then
    echo "No USB printer found. Is it plugged in and switched on? (lsusb)" >&2
    lsusb >&2
    exit 1
fi
echo "Printer: $uri"
lpadmin -p helett -E -v "$uri" -m raw -o printer-is-shared=true \
    -D "Helett H30C Lite 4x6" -L "packing table" 2>&1 | grep -v 'deprecated' || true
lpstat -p helett -v helett
