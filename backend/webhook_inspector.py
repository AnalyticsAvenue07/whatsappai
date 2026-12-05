"""
Webhook payload inspector — captures and logs the EXACT raw payload
that TeleCRM sends to this server.

Run this INSTEAD OF the main backend temporarily to capture
the real TeleCRM payload format.

Usage:
  python webhook_inspector.py
  # Expose via:  npx lt --port 8888 --subdomain crm-inspector
  # Set TeleCRM webhook URL to the lt URL + /capture
  # Create a lead in TeleCRM
  # The exact payload will be printed here

Or use alongside the normal backend on a different port.
"""

import json
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = 8888


class InspectorHandler(BaseHTTPRequestHandler):

    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(content_length)

        ts = datetime.now().isoformat()
        print(f"\n{'='*70}")
        print(f"WEBHOOK_CAPTURED | {ts}")
        print(f"{'='*70}")
        print(f"PATH    : {self.path}")
        print(f"HEADERS :")
        for key, val in self.headers.items():
            print(f"  {key}: {val}")
        print(f"\nRAW BODY ({len(raw_body)} bytes):")
        print(raw_body.decode("utf-8", errors="replace"))
        print()

        try:
            parsed = json.loads(raw_body)
            print("PARSED JSON:")
            print(json.dumps(parsed, indent=2, ensure_ascii=False))
            print()

            # Highlight key fields
            event = (
                parsed.get("eventName") or parsed.get("event") or
                parsed.get("eventType") or parsed.get("type") or "<not found>"
            )
            print(f"EVENT FIELD   : {event!r}")

            lead = parsed.get("lead") or parsed.get("leadData") or parsed.get("data") or parsed
            print(f"LEAD_ID       : {lead.get('_id') or lead.get('id') or lead.get('leadId') or '<not found>'!r}")
            print(f"NAME          : {lead.get('name') or lead.get('customerName') or '<not found>'!r}")
            print(f"PHONE         : {lead.get('phone') or lead.get('mobile') or lead.get('mobileNumber') or '<not found>'!r}")
            print(f"EMAIL         : {lead.get('email') or lead.get('emailAddress') or '<not found>'!r}")

        except json.JSONDecodeError:
            print("WARNING: Body is not valid JSON")

        print(f"{'='*70}\n")

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"captured"}')
        sys.stdout.flush()

    def log_message(self, format, *args):
        pass  # Suppress default HTTP server logs


if __name__ == "__main__":
    print(f"\nWebhook Inspector running on http://0.0.0.0:{PORT}")
    print(f"Expose publicly with:  npx lt --port {PORT} --subdomain crm-wh-inspector")
    print(f"Then set TeleCRM webhook URL to:  https://crm-wh-inspector.loca.lt/capture")
    print(f"Create a lead in TeleCRM to capture the payload.\n")
    server = HTTPServer(("0.0.0.0", PORT), InspectorHandler)
    server.serve_forever()
