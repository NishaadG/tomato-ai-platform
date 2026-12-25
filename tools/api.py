"""Calls one admin address, signed in:  python tools/api.py GET /api/overview   |   python tools/api.py POST /api/evals '{"set": "..."}'"""
import json
import os
import sys

import httpx

with httpx.Client(base_url=os.environ.get("PUBLIC_URL", "http://127.0.0.1:8000"), timeout=100) as http:
    http.post("/api/login", json={"user": "admin", "password": os.environ["ADMIN_PASSWORD"]}).raise_for_status()
    r = http.request(sys.argv[1], sys.argv[2], json=json.loads(sys.argv[3]) if len(sys.argv) > 3 else None)
    print(r.status_code, json.dumps(r.json(), ensure_ascii=False, indent=1))
