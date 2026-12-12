"""Download and parse GDELT Global Knowledge Graph (GKG) 2.1 files."""

from __future__ import annotations

import io
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

import httpx
import logging
import re

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class GkgTone:
    tone: float                     # -100 (very negative) .. +100 (very positive)
    positive_score: float
    negative_score: float
    polarity: float                 # how emotionally charged, regardless of direction
    activity_ref_density: float
    self_group_ref_density: float
    word_count: int


@dataclass
class GkgLocation:
    type: int                       # 1=COUNTRY 2=USSTATE 3=USCITY 4=WORLDCITY 5=WORLDSTATE
    full_name: str
    country_code: str
    adm1_code: str
    adm2_code: str
    lat: float | None
    lon: float | None
    feature_id: str


@dataclass
class GkgAmount:
    amount: float
    object: str


@dataclass
class GkgQuotation:
    verb: str
    quote: str


@dataclass
class GkgRecord:
    record_id: str
    date: datetime | None
    source_collection: int
    source_common_name: str
    url: str
    themes: list[str] = field(default_factory=list)
    locations: list[GkgLocation] = field(default_factory=list)
    persons: list[str] = field(default_factory=list)
    organizations: list[str] = field(default_factory=list)
    all_names: list[str] = field(default_factory=list)
    tone: GkgTone | None = None
    amounts: list[GkgAmount] = field(default_factory=list)
    quotations: list[GkgQuotation] = field(default_factory=list)
    sharing_image: str = ""
    source_language: str | None = None   # ISO639-2, None if originally English
    _raw_gcam: str = field(default="", repr=False)

    @property
    def is_translated(self) -> bool:
        return "-T" in self.record_id.split("-", 1)[-1:][0] if "-" in self.record_id else False

    def gcam(self) -> dict[str, float]:
        """Lazily parse the V2GCAM field (2,300+ emotion/theme dimensions) into
        {"dictID.dimID": score}. Left unparsed on the record by default since
        most consumers only need a handful of dimensions, if any."""
        result: dict[str, float] = {}
        if not self._raw_gcam:
            return result
        for chunk in self._raw_gcam.split(","):
            if ":" not in chunk:
                continue
            key, _, val = chunk.partition(":")
            try:
                result[key] = float(val)
            except ValueError:
                continue
        return result

    def to_dict(self) -> dict:
        """Flat dict compatible in spirit with GdeltClient.search_articles()
        output, enriched with the fields the Doc API can't give you."""
        return {
            "source": "gdelt_gkg",
            "record_id": self.record_id,
            "date": self.date.isoformat() if self.date else None,
            "domain": self.source_common_name,
            "url": self.url,
            "language": self.source_language,
            "themes": self.themes,
            "persons": self.persons,
            "organizations": self.organizations,
            "locations": [l.full_name for l in self.locations],
            "tone": self.tone.tone if self.tone else None,
            "positive_score": self.tone.positive_score if self.tone else None,
            "negative_score": self.tone.negative_score if self.tone else None,
            "polarity": self.tone.polarity if self.tone else None,
        }


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _safe_float(s: str) -> float | None:
    s = s.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _safe_int(s: str) -> int | None:
    s = s.strip()
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _parse_date(s: str) -> datetime | None:
    s = s.strip()
    if len(s) != 14 or not s.isdigit() or s == "0" * 14:
        return None
    try:
        return datetime.strptime(s, "%Y%m%d%H%M%S")
    except ValueError:
        return None


def _parse_name_offset_blocks(field_value: str) -> list[str]:
    """Handles V2ENHANCED{THEMES,PERSONS,ORGANIZATIONS} and V2.1ALLNAMES:
    semicolon-separated blocks, each 'Name,Offset'. Returns deduped names,
    order preserved. Uses rsplit on the last comma so names that themselves
    contain a comma aren't mangled."""
    if not field_value:
        return []
    seen: dict[str, None] = {}
    for block in field_value.split(";"):
        block = block.strip()
        if not block:
            continue
        name, _, _offset = block.rpartition(",")
        name = (name or block).strip()
        if name:
            seen.setdefault(name, None)
    return list(seen.keys())


def _parse_locations(field_value: str) -> list[GkgLocation]:
    """V2ENHANCEDLOCATIONS: semicolon-separated blocks, '#'-delimited fields:
    Type#FullName#CountryCode#ADM1Code#ADM2Code#Lat#Lon#FeatureID#Offset"""
    if not field_value:
        return []
    out = []
    for block in field_value.split(";"):
        parts = block.split("#")
        if len(parts) < 8:
            continue
        try:
            out.append(
                GkgLocation(
                    type=_safe_int(parts[0]) or 0,
                    full_name=parts[1],
                    country_code=parts[2],
                    adm1_code=parts[3],
                    adm2_code=parts[4],
                    lat=_safe_float(parts[5]),
                    lon=_safe_float(parts[6]),
                    feature_id=parts[7],
                )
            )
        except IndexError:
            continue
    return out


def _parse_tone(field_value: str) -> GkgTone | None:
    """V1.5TONE: comma-delimited Tone,Positive,Negative,Polarity,
    ActivityRefDensity,SelfGroupRefDensity,WordCount"""
    if not field_value:
        return None
    parts = field_value.split(",")
    if len(parts) < 6:
        return None
    values = [_safe_float(p) for p in parts[:6]]
    if any(v is None for v in values):
        return None
    word_count = _safe_int(parts[6]) if len(parts) > 6 else 0
    return GkgTone(
        tone=values[0],
        positive_score=values[1],
        negative_score=values[2],
        polarity=values[3],
        activity_ref_density=values[4],
        self_group_ref_density=values[5],
        word_count=word_count or 0,
    )


def _parse_amounts(field_value: str) -> list[GkgAmount]:
    """V2.1AMOUNTS: semicolon-separated blocks of 'Amount,Object,Offset'."""
    if not field_value:
        return []
    out = []
    for block in field_value.split(";"):
        block = block.strip()
        if not block:
            continue
        amount_str, _, rest = block.partition(",")
        obj, _, _offset = rest.rpartition(",")
        amount = _safe_float(amount_str)
        if amount is not None:
            out.append(GkgAmount(amount=amount, object=obj.strip()))
    return out


def _parse_quotations(field_value: str) -> list[GkgQuotation]:
    """V2.1QUOTATIONS: '#'-separated blocks, '|'-delimited Offset|Length|Verb|Quote."""
    if not field_value:
        return []
    out = []
    for block in field_value.split("#"):
        if not block.strip():
            continue
        parts = block.split("|", 3)
        if len(parts) < 4:
            continue
        out.append(GkgQuotation(verb=parts[2].strip(), quote=parts[3].strip()))
    return out


def _parse_translation_info(field_value: str) -> str | None:
    """V2.1TRANSLATIONINFO, e.g. 'srclc:fra; eng:Moses ...' -> 'fra'."""
    if not field_value:
        return None
    for chunk in field_value.split(";"):
        chunk = chunk.strip()
        if chunk.startswith("srclc:"):
            return chunk.split(":", 1)[1].strip() or None
    return None


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------


class GkgParser:
    """Stateless parser for GKG 2.1 tab-delimited lines/files."""

    EXPECTED_FIELDS = 27

    @classmethod
    def parse_line(cls, line: str) -> GkgRecord | None:
        fields_ = line.split("\t")
        if len(fields_) < cls.EXPECTED_FIELDS:
            # Pad defensively rather than dropping the record - trailing
            # fields (translation info, extras xml) are often empty anyway.
            fields_ = fields_ + [""] * (cls.EXPECTED_FIELDS - len(fields_))

        record_id = fields_[0].strip()
        if not record_id:
            return None

        return GkgRecord(
            record_id=record_id,
            date=_parse_date(fields_[1]),
            source_collection=_safe_int(fields_[2]) or 0,
            source_common_name=fields_[3].strip(),
            url=fields_[4].strip(),
            themes=_parse_name_offset_blocks(fields_[8]),
            locations=_parse_locations(fields_[10]),
            persons=_parse_name_offset_blocks(fields_[12]),
            organizations=_parse_name_offset_blocks(fields_[14]),
            tone=_parse_tone(fields_[15]),
            _raw_gcam=fields_[17],
            sharing_image=fields_[18].strip(),
            quotations=_parse_quotations(fields_[22]),
            all_names=_parse_name_offset_blocks(fields_[23]),
            amounts=_parse_amounts(fields_[24]),
            source_language=_parse_translation_info(fields_[25]),
        )

    @classmethod
    def parse_lines(cls, lines: Iterable[str]) -> list[GkgRecord]:
        records: list[GkgRecord] = []
        skipped = 0
        for line in lines:
            line = line.rstrip("\r\n")
            if not line:
                continue
            try:
                rec = cls.parse_line(line)
                if rec is not None:
                    records.append(rec)
                else:
                    skipped += 1
            except Exception as e:
                skipped += 1
                logger.debug(f"Skipping malformed GKG line: {e}")
        if skipped:
            logger.warning(f"GKG parse: skipped {skipped} malformed/empty line(s), kept {len(records)}.")
        return records

    @classmethod
    def parse_bytes(cls, raw: bytes) -> list[GkgRecord]:
        text = raw.decode("utf-8", errors="replace")
        return cls.parse_lines(text.splitlines())


# ---------------------------------------------------------------------------
# Downloader for the raw gdeltv2 feed (no API rate limit, updated every 15 min)
# ---------------------------------------------------------------------------


class GkgFetcher:
    LASTUPDATE_URL = "http://data.gdeltproject.org/gdeltv2/lastupdate.txt"
    BASE = "http://data.gdeltproject.org/gdeltv2"

    def __init__(self, timeout: float = 30.0):
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": "gkg-lite/0.1"
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "GkgFetcher":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def latest_gkg_url(self) -> str:
        """lastupdate.txt lists the 3 newest files (events/mentions/gkg),
        one per line as '<size> <md5> <url>'. Return the .gkg.csv.zip one."""
        r = self._client.get(self.LASTUPDATE_URL)
        r.raise_for_status()
        for line in r.text.splitlines():
            parts = line.strip().split(" ")
            if parts and parts[-1].endswith(".gkg.csv.zip"):
                return parts[-1]
        raise ValueError("lastupdate.txt contained no .gkg.csv.zip entry")

    def url_for(self, when: datetime) -> str:
        """Deterministic URL for the 15-min slot containing `when`
        (files land at :00/:15/:30/:45). Useful for backfilling a specific
        window without going through lastupdate.txt."""
        # strip tz for stable formatting
        if when.tzinfo is not None:
            when = when.astimezone(timezone.utc).replace(tzinfo=None)
        slot_minute = (when.minute // 15) * 15
        slot = when.replace(minute=slot_minute, second=0, microsecond=0)
        return f"{self.BASE}/{slot.strftime('%Y%m%d%H%M%S')}.gkg.csv.zip"

    @staticmethod
    def previous_slot(when: datetime) -> datetime:
        """Return the 15-minute slot immediately before `when`'s slot."""
        if when.tzinfo is not None:
            when = when.astimezone(timezone.utc).replace(tzinfo=None)
        slot_minute = (when.minute // 15) * 15
        slot = when.replace(minute=slot_minute, second=0, microsecond=0)
        return slot - timedelta(minutes=15)

    @staticmethod
    def _slot_from_gkg_url(url: str) -> datetime | None:
        """Parse YYYYMMDDHHMMSS from a GKG zip URL."""
        import re
        m = re.search(r"(\d{14})\.gkg\.csv\.zip", url)
        if not m:
            return None
        try:
            return datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
        except ValueError:
            return None

    def fetch(self, url: str, retries: int = 3, *, quiet_404: bool = False) -> list[GkgRecord]:
        """Download + unzip + parse a single .gkg.csv.zip. These are plain
        static file downloads, not the throttled Doc API, so no rate-limit
        machinery here - just ordinary transient-error retries.

        quiet_404: log 404 at debug (used during walk-back intermediate tries).
        """
        r = None
        for attempt in range(retries + 1):
            try:
                r = self._client.get(url)
                if r.status_code == 404:
                    msg = f"GKG file not (yet) available: {url}"
                    if quiet_404:
                        logger.debug(msg)
                    else:
                        logger.warning(msg)
                    return []
                r.raise_for_status()
                break
            except (httpx.TimeoutException, httpx.TransportError) as e:
                logger.warning(f"GKG download issue (attempt {attempt + 1}/{retries + 1}): {e}")
            except httpx.HTTPStatusError as e:
                logger.error(f"GKG download HTTP error {e.response.status_code}: {url}")
                return []
            if attempt < retries:
                time.sleep(2 ** attempt)
        else:
            logger.error(f"Giving up on GKG download after {retries + 1} attempts: {url}")
            return []

        try:
            with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                names = zf.namelist()
                if not names:
                    logger.warning(f"GKG zip had no entries: {url}")
                    return []
                raw = zf.read(names[0])
        except zipfile.BadZipFile as e:
            logger.error(f"GKG file was not a valid zip ({url}): {e}")
            return []

        return GkgParser.parse_bytes(raw)

    def fetch_latest(self, max_walkback: int = 4) -> list[GkgRecord]:
        """Fetch the newest available GKG file.

        1. Prefer URL from lastupdate.txt
        2. On 404/empty, walk back up to `max_walkback` prior 15-min slots
           (publication often lags the slot end by several minutes)
        """
        url: str | None = None
        try:
            url = self.latest_gkg_url()
        except Exception as e:
            logger.warning(f"GKG lastupdate.txt failed: {e}")

        if url:
            records = self.fetch(url, quiet_404=True)
            if records:
                return records
            start = self._slot_from_gkg_url(url)
            if start is None:
                start = datetime.now(timezone.utc).replace(tzinfo=None)
            # failed primary – start walk-back from previous slot
            when = self.previous_slot(start)
        else:
            # no lastupdate – start one full slot behind wall clock
            when = self.previous_slot(datetime.now(timezone.utc).replace(tzinfo=None))

        for step in range(max(0, max_walkback)):
            candidate = self.url_for(when)
            records = self.fetch(candidate, quiet_404=True)
            if records:
                logger.info(
                    f"GKG walk-back: using slot {when.strftime('%Y%m%d%H%M%S')} "
                    f"(step {step + 1}/{max_walkback})"
                )
                return records
            when = self.previous_slot(when)

        logger.warning(
            f"GKG walk-back exhausted after {max_walkback} slots – no file available"
        )
        return []

    def fetch_at(self, when: datetime, *, walkback: int = 0) -> list[GkgRecord]:
        """Fetch GKG for a specific time; optional walk-back if that slot is missing."""
        records = self.fetch(self.url_for(when))
        if records or walkback <= 0:
            return records
        when = self.previous_slot(when)
        for step in range(walkback):
            records = self.fetch(self.url_for(when), quiet_404=True)
            if records:
                logger.info(
                    f"GKG fetch_at walk-back: slot {when.strftime('%Y%m%d%H%M%S')} "
                    f"(step {step + 1})"
                )
                return records
            when = self.previous_slot(when)
        return []


# ---------------------------------------------------------------------------
# Convenience filters - the kind of thing a trading signal layer needs
# ---------------------------------------------------------------------------


def _pattern(keywords: Iterable[str]) -> re.Pattern[str] | None:
    words = [re.escape(k.strip()) for k in keywords if k.strip()]
    if not words:
        return None
    # Letters and digits bound a word; "_" does not, so themes like ARMS_DEAL match "arms".
    return re.compile(r"(?<![^\W_])(?:" + "|".join(words) + r")(?![^\W_])", re.IGNORECASE)


def filter_by_keywords(records: list[GkgRecord], keywords: Iterable[str]) -> list[GkgRecord]:
    """Keep records where any keyword occurs as a whole word in the URL, source,
    themes, persons, organizations or names."""
    pattern = _pattern(keywords)
    if pattern is None:
        return []
    return [
        r for r in records
        if any(
            pattern.search(h)
            for h in (r.url, r.source_common_name, *r.themes, *r.persons, *r.organizations, *r.all_names)
        )
    ]


def average_tone(records: list[GkgRecord]) -> float | None:
    tones = [r.tone.tone for r in records if r.tone is not None]
    return sum(tones) / len(tones) if tones else None
