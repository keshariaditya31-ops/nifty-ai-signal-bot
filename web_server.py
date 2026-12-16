import os
import threading
from datetime import datetime, timezone, timedelta
from flask import Flask, request, jsonify
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
_run_lock = threading.Lock()

def _execute_bot_cycle():
    if not _run_lock.acquire(blocking=False):
        print("[WebRunner] Previous cycle still running, skipping overlap.")
        return
    try:
        from cloud_runner import run_single_cloud_check
        run_single_cloud_check()
    except Exception as e:
        print(f"[WebRunner] Error during run_single_cloud_check: {e}")
    finally:
        _run_lock.release()

@app.route("/", methods=["GET"])
def health():
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    return jsonify({"status": "alive", "service": "nifty-ai-signal-bot", "time_ist": now_ist}), 200

@app.route("/run", methods=["GET", "POST"])
def trigger_run():
    expected_key = os.getenv("RUN_SECRET", "").strip()
    provided_key = (request.args.get("key") or request.headers.get("X-Run-Key") or "").strip()
    if expected_key and provided_key != expected_key:
        return jsonify({"status": "unauthorized"}), 401

    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    t = threading.Thread(target=_execute_bot_cycle, daemon=True)
    t.start()
    return jsonify({"status": "triggered", "time_ist": now_ist}), 200

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
