# USB printer bridge: runs as root because the printer's raw usbfs node (/dev/bus/usb/...)
# is root-only in the LXC. It only talks USB and a Unix socket: no network, no PDF parsing.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libusb-1.0-0 && rm -rf /var/lib/apt/lists/*
WORKDIR /bridge
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY printer_bridge.py .
ENV PYTHONUNBUFFERED=1
CMD ["python", "printer_bridge.py"]
