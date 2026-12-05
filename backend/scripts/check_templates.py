import os
import sys
import json
import urllib.request

if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

def load_env(path: str) -> dict:
    env_vars = {}
    if not os.path.exists(path):
        return env_vars
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env_vars[k.strip()] = v.strip()
    return env_vars

ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
env = load_env(ENV_PATH)
TOKEN = env.get("WHATSAPP_CLOUD_ACCESS_TOKEN", "")
WABA_ID = env.get("META_WABA_ID", "")

url = f"https://graph.facebook.com/v21.0/{WABA_ID}/message_templates?limit=100"
req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})

with urllib.request.urlopen(req) as resp:
    data = json.loads(resp.read().decode("utf-8"))
    templates = data.get("data", [])
    print(f"Total templates in WABA: {len(templates)}")
    for t in templates:
        print(f"Template: {t.get('name'):32} | Status: {t.get('status'):10} | Cat: {t.get('category'):10} | ID: {t.get('id')}")
        if t.get("status") in ("REJECTED", "PAUSED", "DISABLED") or t.get("reason"):
            print("  Details / Reason:", json.dumps(t, indent=2))
