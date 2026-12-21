import base64
import csv
import io
import os
import time
import requests
import struct
import zlib
import tempfile
import openpyxl
import yfinance as yf
import json
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, time as dt_time, timedelta, timezone
from export_pwa import generate_excel_response, get_manifest_response, make_png_response
from flask import Flask, jsonify, render_template, request
from logger_config import LOG_BUFFER, get_logger
from nse_alerts import build_news_and_filings_alert
from stock_fetcher import fetch_batch_prices, get_all_nse_symbols
from telegram_bot import (
    _get_scanner_queue_from_telegram,
    run_price_gain_scanner,
    send_telegram_alert,
)

logger = get_logger(__name__)
app = Flask(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

def _is_nse_alert_window() -> bool:
    now_ist = datetime.now(IST)
    if now_ist.weekday() >= 5:  # Saturday or Sunday
        return False
    return dt_time(9, 15) <= now_ist.time() <= dt_time(15, 30)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/logs")
def api_logs():
    return jsonify({"logs": list(reversed(LOG_BUFFER))})


@app.route("/api/symbols")
def api_symbols():
    return jsonify(get_all_nse_symbols())


@app.route("/api/prices", methods=["POST"])
def api_prices():
    return jsonify(fetch_batch_prices((request.json or {}).get("symbols", [])))


@app.route("/api/export", methods=["POST"])
def api_export():
    rows = (request.get_json(silent=True) or {}).get("stocks", [])
    return generate_excel_response(rows)


@app.route("/icon-192.png")
def icon_192():
    return make_png_response(192)


@app.route("/icon-512.png")
def icon_512():
    return make_png_response(512)


@app.route("/manifest.json")
def manifest():
    return get_manifest_response()


@app.route("/api/test-tg", methods=["GET"])
def api_test_tg():
    reply = send_telegram_alert(
        "✅ Test Alert: Python + Vercel + Telegram Bot connected!"
    )
    return jsonify({"status": "ok", "telegram_reply": reply})


@app.route("/api/queue", methods=["GET"])
def api_queue():
    try:
        alerted, queue, pinned_id = _get_scanner_queue_from_telegram()
        if alerted is None:
            return jsonify({"status": "error", "reason": "Telegram API unreachable"}), 200
        return jsonify({
            "status": "ok",
            "date_ist": datetime.now(IST).strftime("%Y-%m-%d"),
            "total_alerted_today": len(alerted),
            "alerted_symbols": alerted,
            "remaining_in_queue": len(queue),
            "queue_symbols": queue,
            "pinned_message_id": pinned_id,
        })
    except Exception as err:
        return jsonify({"status": "error", "details": str(err)}), 200


@app.route("/api/check-alerts", methods=["GET"])
def api_check_alerts():
    try:
        force = request.args.get("force") == "1"
        if not force and not _is_nse_alert_window():
            return jsonify({
                "status": "skipped",
                "reason": "Outside NSE live market hours (Mon-Fri 9:15 AM - 3:30 PM IST)",
            }), 200
        return jsonify(run_price_gain_scanner())
    except Exception as err:
        return jsonify({"status": "error", "details": str(err)}), 200


@app.route("/api/check-news", methods=["GET"])
def api_check_news():
    try:
        force = request.args.get("force") == "1"
        if not force and not _is_nse_alert_window():
            return (
                jsonify({
                    "status": "skipped",
                    "reason": (
                        "Outside NSE live market hours (Mon-Fri 9:15 AM - 3:30"
                        " PM IST)"
                    ),
                }),
                200,
            )

        symbol = request.args.get("symbol", "").strip().upper()
        mins = int(request.args.get("mins", 60))
        view_only = request.args.get("view") == "1"
        messages, updates, debug = build_news_and_filings_alert(
            symbol=symbol, max_age_mins=mins
        )
        if not view_only:
            for msg in messages:
                send_telegram_alert(msg)
        return jsonify({
            "status": "ok",
            "symbol": symbol or "NSE_MARKET",
            "alerts_sent": 0 if view_only else len(messages),
            "updates": updates,
            "debug": debug,
        })
    except Exception as err:
        return jsonify({"status": "error", "details": str(err)}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
