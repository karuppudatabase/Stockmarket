import io
import struct
import zlib
from flask import Response, jsonify, send_file
import openpyxl


def generate_excel_response(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "NSE Screener"
    ws.append([
        "Symbol",
        "Live Price (INR)",
        "Value Diff",
        "Change (%)",
        "Day High",
        "Day Low",
    ])
    for item in rows:
        ws.append([
            item.get("symbol", ""),
            item.get("price", ""),
            item.get("change", ""),
            item.get("pct_change", ""),
            item.get("high", ""),
            item.get("low", ""),
        ])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name="NSE_Live_Screener.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def make_png_response(size):
    bg, fg, margin = b"\x0f\x17\x2a\xff", b"\x38\xbd\xf8\xff", size // 4
    rows = [
        bytes(
            bytearray(b"\x00")
            + b"".join(
                fg if (margin <= x < size - margin and margin <= y < size - margin) else bg
                for x in range(size)
            )
        )
        for y in range(size)
    ]
    raw = b"".join(rows)

    def chunk(tag, data):
        return (
            struct.pack("!I", len(data))
            + tag
            + data
            + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    return Response(png_bytes, mimetype="image/png")


def get_manifest_response():
    return jsonify({
        "id": "/",
        "name": "NSE Live Watchlist",
        "short_name": "NSE Watchlist",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
        ],
    })
