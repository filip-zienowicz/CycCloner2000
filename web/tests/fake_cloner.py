#!/usr/bin/env python3
"""No device access. Behaviour is selected by the image name."""
import os
import subprocess
import sys
import time
from pathlib import Path

kind = sys.argv[1]
image = sys.argv[3] if kind == "clone" else Path(sys.argv[2]).name
print("[INFO] Restoring partition table", flush=True)
print("[INFO] Restoring partition 1/2 to /dev/fake1...", flush=True)
print("\033[34mCompleted: 25.50%\033[0m", end="\r", flush=True)
print("500 bytes (500 B) copied, 1 s, 500 B/s", flush=True)
# Exercise the real engine's stderr redirection convention.
with open(os.environ['LOG_FILE'], 'a') as log:
    log.write('Completed: 62.50%\r')
    log.flush()
if image.startswith('slow'):
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])
    time.sleep(20)
else:
    time.sleep(.15)
print("[INFO] Restoring partition 2/2 to /dev/fake2...", flush=True)
print("Completed: 100.00%", flush=True)
if image.startswith(('fail', 'logged')):
    print("\033[31m[ERROR] Testowy błąd nośnika\033[0m", flush=True)
    sys.exit(0 if image.startswith('logged') else 1)
print("[INFO] Installing bootloader...", flush=True)
print("[SUCCESS] done", flush=True)
