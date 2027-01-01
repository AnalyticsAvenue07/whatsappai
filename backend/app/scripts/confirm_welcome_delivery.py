"""Record verified receipt of a welcome message without contacting Meta."""

import argparse
from datetime import datetime, timezone
import json

from app.database import SessionLocal
from app.services.welcome_delivery import record_recipient_confirmation


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lead-id", type=int, required=True)
    parser.add_argument("--event-id", type=int, required=True)
    parser.add_argument("--wamid", required=True)
    parser.add_argument("--recorded-by", required=True)
    parser.add_argument("--evidence-ref", required=True)
    args = parser.parse_args()

    with SessionLocal.begin() as db:
        result = record_recipient_confirmation(
            db, **vars(args), observed_at=datetime.now(timezone.utc)
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
