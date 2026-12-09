#!/usr/bin/env python3
"""USB process fixture: no device commands, mounts or disk access."""
import json
import sys
import time

job = json.loads(sys.argv[1])["job"]
print(f"[INFO] SERIAL={job['disk']['serial']} LABEL={job['label']}", flush=True)
print("[USB] 25 kopiowanie paczki", flush=True)
time.sleep(20 if (job['package'] or '').startswith('slow') else .15)
if (job['package'] or '').startswith('fail'):
    print('[ERROR] Testowy błąd USB', flush=True)
    sys.exit(1)
print('[USB] 80 weryfikacja listy plików i SHA-256', flush=True)
print('[SUCCESS] done', flush=True)
