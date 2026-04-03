# =============================================================================
# Niimbot B1 Label Print Server
# =============================================================================
# Requirements: pip install flask niimprint pillow flask-cors pyserial
#
# Usage:
#   1. pip install flask niimprint pillow flask-cors pyserial
#   2. Connect Niimbot B1 via USB cable
#   3. python print_server.py
#   4. Open http://localhost:5000 in browser
#   5. Design label → Click Print
# =============================================================================

import base64
import io
import math
import struct
import threading
import time
import traceback

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from PIL import Image, ImageOps
from niimprint import PrinterClient, SerialTransport, InfoEnum, NiimbotPacket

app = Flask(__name__)
CORS(app)

# ---------------------------------------------------------------------------
# Single persistent connection with thread lock
# ---------------------------------------------------------------------------
_lock = threading.Lock()
_printer = None
_transport = None
_cached_info = {}


def _ensure_connected():
    """Connect once, reuse. Returns (printer, info) or raises."""
    global _printer, _transport, _cached_info

    if _printer and _transport and _transport._serial.is_open:
        return _printer

    # Close stale connection
    _disconnect()

    transport = SerialTransport(port="auto")
    printer = PrinterClient(transport)
    _transport = transport
    _printer = printer

    # Cache device info on connect (doesn't change)
    info = {}
    for key, name in [
        (InfoEnum.DENSITY, "density"),
        (InfoEnum.LABELTYPE, "label_type"),
        (InfoEnum.BATTERY, "battery"),
        (InfoEnum.SOFTVERSION, "sw_version"),
        (InfoEnum.HARDVERSION, "hw_version"),
    ]:
        try:
            info[name] = printer.get_info(key)
        except Exception:
            pass
    try:
        raw = printer.get_info(InfoEnum.DEVICESERIAL)
        if raw:
            info["serial"] = bytes.fromhex(raw).decode("ascii", errors="replace")
    except Exception:
        info["serial"] = "N/A"
    try:
        rfid = printer.get_rfid()
        if rfid:
            info["paper"] = {
                "barcode": rfid.get("barcode", ""),
                "serial": rfid.get("serial", ""),
                "total_labels": rfid.get("total_len", 0),
                "used_labels": rfid.get("used_len", 0),
                "remaining": rfid.get("total_len", 0) - rfid.get("used_len", 0),
                "type": rfid.get("type", 0),
            }
    except Exception:
        pass

    _cached_info = info
    return printer


def _disconnect():
    global _printer, _transport
    try:
        if _transport and _transport._serial.is_open:
            _transport._serial.close()
    except Exception:
        pass
    _printer = None
    _transport = None


def _refresh_paper_info():
    """Update just the paper/battery info (changes between prints)."""
    global _cached_info
    if not _printer:
        return
    try:
        _cached_info["battery"] = _printer.get_info(InfoEnum.BATTERY)
    except Exception:
        pass
    try:
        rfid = _printer.get_rfid()
        if rfid:
            _cached_info["paper"] = {
                "barcode": rfid.get("barcode", ""),
                "serial": rfid.get("serial", ""),
                "total_labels": rfid.get("total_len", 0),
                "used_labels": rfid.get("used_len", 0),
                "remaining": rfid.get("total_len", 0) - rfid.get("used_len", 0),
                "type": rfid.get("type", 0),
            }
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Custom print with pacing (prevents serial buffer overflow)
# ---------------------------------------------------------------------------

def _print_image_paced(printer, image, density=3):
    """Print image with small delays between lines to avoid buffer overflow."""
    printer.set_label_density(density)
    printer.set_label_type(1)
    printer.start_print()
    printer.start_page_print()
    printer.set_dimension(image.height, image.width)

    # Encode and send line by line with pacing
    img = ImageOps.invert(image.convert("L")).convert("1")
    total_lines = img.height
    print(f"  [PRINT] Sending {total_lines} lines ({img.width}x{img.height})...")

    for y in range(img.height):
        line_data = [img.getpixel((x, y)) for x in range(img.width)]
        line_data = "".join("0" if pix == 0 else "1" for pix in line_data)
        line_data = int(line_data, 2).to_bytes(math.ceil(img.width / 8), "big")
        counts = (0, 0, 0)
        header = struct.pack(">H3BB", y, *counts, 1)
        pkt = NiimbotPacket(0x85, header + line_data)
        printer._send(pkt)

        # Pace: delay every line to prevent buffer overflow
        time.sleep(0.015)

    printer.end_page_print()
    time.sleep(0.3)
    while not printer.end_print():
        time.sleep(0.1)

    print(f"  [PRINT] Done!")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/health", methods=["GET"])
def health():
    with _lock:
        try:
            _ensure_connected()
            return jsonify({
                "status": "ok",
                "printer": "connected",
                "info": _cached_info,
            })
        except Exception as exc:
            _disconnect()
            print(f"  [DEBUG] {exc}")
            return jsonify({
                "status": "ok",
                "printer": "disconnected",
                "info": {},
            })


@app.route("/printer-info", methods=["GET"])
def printer_info():
    with _lock:
        try:
            _ensure_connected()
            _refresh_paper_info()
            return jsonify(_cached_info)
        except Exception as exc:
            _disconnect()
            return jsonify({"error": str(exc)}), 503


@app.route("/rfid-raw", methods=["GET"])
def rfid_raw():
    """Return raw RFID data for paper size debugging."""
    import struct
    with _lock:
        try:
            printer = _ensure_connected()
            packet = printer._transceive(0x1A, b'\x01')
            data = packet.data
            result = {"raw_hex": data.hex(), "raw_bytes": list(data)}

            if data[0] != 0:
                idx = 0
                uuid = data[0:8].hex()
                idx = 8
                result["uuid"] = uuid

                barcode_len = data[idx]; idx += 1
                barcode = data[idx:idx+barcode_len].decode()
                idx += barcode_len
                result["barcode"] = barcode

                serial_len = data[idx]; idx += 1
                serial = data[idx:idx+serial_len].decode()
                idx += serial_len
                result["serial"] = serial

                remaining = data[idx:]
                result["remaining_hex"] = remaining.hex()
                result["remaining_bytes"] = list(remaining)

                # Parse remaining as big-endian uint16 values
                uint16s = []
                for i in range(0, len(remaining) - 1, 2):
                    uint16s.append(struct.unpack(">H", remaining[i:i+2])[0])
                result["remaining_uint16"] = uint16s
                if len(remaining) > 4:
                    result["total_len"] = uint16s[-3] if len(uint16s) >= 3 else None
                    result["used_len"] = uint16s[-2] if len(uint16s) >= 2 else None
                    result["type"] = remaining[-1] if remaining else None

            return jsonify(result)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500


@app.route("/print", methods=["POST"])
def print_label():
    data = request.get_json(silent=True)
    if not data or "image" not in data:
        return jsonify({"error": "Missing 'image' field (base64 PNG)"}), 400

    quantity = max(1, min(int(data.get("quantity", 1)), 10))
    density = max(1, min(int(data.get("density", 3)), 5))

    # Decode base64 PNG
    try:
        image_data = data["image"]
        if "," in image_data:
            image_data = image_data.split(",", 1)[1]
        raw = base64.b64decode(image_data)
        img = Image.open(io.BytesIO(raw))
    except Exception as exc:
        return jsonify({"error": f"Invalid image data: {exc}"}), 400

    with _lock:
        try:
            printer = _ensure_connected()

            for i in range(quantity):
                _print_image_paced(printer, img, density=density)

            # Refresh paper count after printing
            _refresh_paper_info()

            return jsonify({"success": True, "quantity": quantity})

        except Exception as exc:
            _disconnect()
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("=" * 60)
    print("  Niimbot B1 Print Server")
    print("  http://localhost:5000")
    print("=" * 60)

    try:
        with _lock:
            _ensure_connected()
        info = _cached_info
        print(f"  Printer connected!")
        if "serial" in info:
            print(f"  Serial: {info['serial']}")
        if "battery" in info:
            print(f"  Battery: {info['battery']}%")
        if "paper" in info:
            p = info["paper"]
            print(f"  Paper: {p['remaining']}/{p['total_labels']} labels remaining")
            print(f"  Paper type: {p['type']} — Barcode: {p['barcode']}")
    except Exception as exc:
        print(f"  ⚠  Printer not detected: {exc}")

    print("=" * 60)
    app.run(host="0.0.0.0", port=5000, debug=False)
