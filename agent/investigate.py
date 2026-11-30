"""
Run an investigation by hand (instead of waiting for an alert).

    docker compose exec incident-agent python investigate.py              # latest incident
    docker compose exec incident-agent python investigate.py --incident inc-20261129-081802
"""
import argparse
import json
import logging
import os
from pathlib import Path

from investigator import format_diagnosis, investigate, save_record, window_for

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

parser = argparse.ArgumentParser()
parser.add_argument("--incident", help="incident id (default: the latest one)")
args = parser.parse_args()

incidents = json.loads((Path(os.getenv("DATA_DIR", "/data")) / "incidents.json").read_text())
incident = incidents[args.incident] if args.incident else max(incidents.values(), key=lambda i: i["opened_at"])
start, end = window_for(incident)
print(f"Investigating {incident['id']} ({len(incident['alerts'])} alerts), window {start:%H:%M:%S}-{end:%H:%M:%S} UTC\n")

record = investigate(incident, start, end)
print("\n" + format_diagnosis(record))
print(f"\nFull trace of every step: {save_record(record)}")