#!/usr/bin/env python3
import os
import datetime
import subprocess
import sys  # <-- New import

LOG_FILE = os.path.join(os.getcwd(), "logs", "system.log")

def log(message):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    with open(LOG_FILE, "a") as f:
        f.write(f"[{now}] {message}\n")
    print(f"[{now}] {message}")

def run_os3_pipeline():
    log("=== OS3 AUTONOMOUS SEQUENCE STARTED ===")
    
    # 1. CHECK GPS (Mock)
    log("Checking GPS for accurate UTC time... (Mock: Locked)")
    
    # 2. RUN CALIBRATION (Mock)
    log("Running star-based calibration... (Mock: [HT] Matrix generated)")
    
    # 3. CAPTURE IMAGE
    log("Executing camera capture script...")
    try:
        # Using sys.executable ensures it uses the same Python version you started with
        subprocess.run([sys.executable, "bin/capture.py"], check=True)
    except subprocess.CalledProcessError:
        log("ERROR: Camera capture failed!")
        return

    # 4. UPLOAD IMAGE
    log("Executing upload script...")
    try:
        subprocess.run([sys.executable, "bin/upload.py"], check=True)
    except subprocess.CalledProcessError:
        log("ERROR: Upload failed!")

    log("=== OS3 AUTONOMOUS SEQUENCE COMPLETED ===")

if __name__ == "__main__":
    run_os3_pipeline()