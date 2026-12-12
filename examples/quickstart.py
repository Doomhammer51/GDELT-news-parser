"""Download the newest GKG file and show the records that mention a keyword."""

import logging

from gkglite import GkgFetcher, average_tone, filter_by_keywords

KEYWORDS = ["Rheinmetall", "defence", "defense"]

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

with GkgFetcher() as fetcher:
    records = fetcher.fetch_latest()

if not records:
    raise SystemExit("No data downloaded. Check your internet connection and try again.")

hits = filter_by_keywords(records, KEYWORDS)
tone = average_tone(hits)

print(f"{len(records)} records downloaded, {len(hits)} match {', '.join(KEYWORDS)}")
if tone is not None:
    print(f"Average tone: {tone:.2f}")
for record in hits[:5]:
    print(record.url)
