"""Conservative XMLTV exporter. Uses only public, permitted EPG access."""
import json
import os
import sys
import time
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
YEREVAN = ZoneInfo("Asia/Yerevan")
BASE = "https://kcell.server-api.lfstrm.tv/epg/v2/schedules/"
PILOT = ("000009742", "000008054", "000007625", "000000707", "000000160")
# Public client parameters observed in the provided EPG requests.
# No account credentials, cookies, personal device identifiers or proxies.
PARAMS = {
    "app.version": "3.9.13", "app.hash": "1ff0e3a4",
    "app.buildDate": "1777986982000", "app.id": "sequoia",
    "app.buildType": "portal", "app.whitelabel": "kcell",
    "app.hostname": "", "app.env": "", "device.type": "pc",
    "device.brand": "pc", "device.model": "none",
}
DELAY = 5.0
MAX_SPREADS = 8

class StopUpdate(Exception):
    pass

class ScheduleError(Exception):
    """An isolated HTTP 500 without Retry-After. Do not retry this schedule."""
    pass

def dt(value):
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("Missing timezone in API date")
    return value.astimezone(YEREVAN)

def xmltime(value):
    return value.astimezone(YEREVAN).strftime("%Y%m%d%H%M%S %z")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class Client:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())
        self.last_finished = None
        self.requests = 0

    def get(self, schedule, endpoint, **extra):
        if self.last_finished is not None:
            time.sleep(max(0, DELAY - (time.monotonic() - self.last_finished)))
        url = BASE + urllib.parse.quote(schedule, safe="") + "/" + endpoint
        url += "?" + urllib.parse.urlencode({**PARAMS, **extra})
        req = urllib.request.Request(url, headers={
            "Accept": "application/json", "User-Agent": "MobiKino-EPG/1.0"
        })
        self.requests += 1
        try:
            with self.opener.open(req, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            retry = exc.headers.get("Retry-After")
            message = f"{schedule}/{endpoint}: HTTP {exc.code}"
            if retry:
                message += f"; Retry-After: {retry}"
            if exc.code == 500 and not retry:
                raise ScheduleError(message) from exc
            raise StopUpdate(message + "; запросы прекращены, старый XML сохранён") from exc
        except (OSError, ValueError) as exc:
            raise StopUpdate(f"{schedule}/{endpoint}: {exc}; обновление остановлено") from exc
        finally:
            self.last_finished = time.monotonic()

def window(now):
    start = now.astimezone(YEREVAN).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=7)

def parse_events(pages, start, end):
    found = {}
    for page in pages:
        for e in page["events"]:
            begin, stop = dt(e["scheduledFor"]["begin"]), dt(e["scheduledFor"]["end"])
            if stop <= begin:
                continue
            title = str(e.get("title") or "").strip()
            if title and begin < end and stop > start:
                key = (begin, stop, title)
                logo = e.get("logoUrl")
                logo = logo.strip() if isinstance(logo, str) else ""
                if not logo.startswith(("https://", "http://")):
                    logo = ""
                description = e.get("eventDescriptionMedium")
                description = description.strip() if isinstance(description, str) else ""
                # Preserve available metadata across overlapping spread pages.
                if key in found:
                    old = found[key]
                    logo = logo or old[3]
                    description = description or old[4]
                found[key] = (begin, stop, title, logo, description)
    return sorted(found.values())

def collect(client, schedule, start, end):
    index = client.get(schedule, "index")
    pages = [p for p in index["pages"]
             if dt(p["coveredInterval"]["begin"]) < end
             and dt(p["coveredInterval"]["end"]) > start]
    pages.sort(key=lambda p: dt(p["coveredInterval"]["begin"]))
    wanted = [p["pageId"] for p in pages]
    remaining = set(wanted)
    collected = []
    for _ in range(MAX_SPREADS):
        if not remaining:
            break
        # A spread usually includes the previous, current and next 12h pages.
        i = next(i for i, key in enumerate(wanted) if key in remaining)
        central = wanted[i+1] if i+1 < len(wanted) and wanted[i+1] in remaining else wanted[i]
        result = client.get(schedule, "spread", centralPageId=central)
        returned = result["pagesWithEvents"]
        covered = {p["pageId"] for p in returned} & remaining
        # Use only pages listed by the index for this window.
        collected.extend(p for p in returned if p["pageId"] in wanted)
        if not covered:
            print(f"ПРЕДУПРЕЖДЕНИЕ: {schedule}: spread не вернул новые запрошенные страницы; без повтора", flush=True)
            break
        remaining -= covered
    if remaining:
        print(f"ПРЕДУПРЕЖДЕНИЕ: {schedule}: неполное расписание, отсутствуют {len(remaining)} страниц", flush=True)
    events = parse_events(collected, start, end)
    if events:
        print(f"{schedule}: {len(events)} передач; до {max(e[1] for e in events):%d.%m %H:%M}", flush=True)
    else:
        print(f"{schedule}: нет доступных передач", flush=True)
    return events, bool(remaining)

def build(channels, schedules, previous, start, end, partial=()):
    root = ET.Element("tv", {"generator-info-name": "MobiKino-EPG"})
    for c in channels:
        elem = ET.SubElement(root, "channel", id="mobikino."+c["id"])
        ET.SubElement(elem, "display-name").text = c["name"]
        if c.get("logo"):
            ET.SubElement(elem, "icon", src=c["logo"])
    old = {}
    if previous is not None:
        for p in previous.findall("programme"):
            old.setdefault(p.get("channel"), []).append(p)
    for c in channels:
        cid = "mobikino."+c["id"]
        events = schedules.get(c["schedule_id"], [])
        if not events:
            # Retain only still-relevant old entries for channels with no new data.
            for p in old.get(cid, []):
                a = datetime.strptime(p.attrib["start"], "%Y%m%d%H%M%S %z")
                b = datetime.strptime(p.attrib["stop"], "%Y%m%d%H%M%S %z")
                if a < end and b > start:
                    root.append(p)
            continue
        programmes = []
        for a, b, title, logo, description in events:
            p = ET.Element("programme", channel=cid, start=xmltime(a), stop=xmltime(b))
            ET.SubElement(p, "title").text = title
            if description:
                ET.SubElement(p, "desc").text = description
            if logo:
                ET.SubElement(p, "icon", src=logo)
            programmes.append((a, b, p))
        if c["schedule_id"] in partial:
            # Fill gaps in partial schedules with still-relevant previous entries.
            # New programmes always take precedence over overlapping old ones.
            for p in old.get(cid, []):
                a = datetime.strptime(p.attrib["start"], "%Y%m%d%H%M%S %z")
                b = datetime.strptime(p.attrib["stop"], "%Y%m%d%H%M%S %z")
                if a < end and b > start and not any(a < y and b > x for x, y, _ in programmes):
                    programmes.append((a, b, p))
        for _, _, p in sorted(programmes, key=lambda entry: (entry[0], entry[1])):
            root.append(p)
    if not root.findall("programme"):
        raise StopUpdate("Ни одной передачи: прежний EPG не заменён")
    return root

def atomic_write(root, path):
    ET.indent(root, space="  ")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            ET.ElementTree(root).write(f, encoding="utf-8", xml_declaration=True)
        ET.parse(tmp)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

def collect_all(client, requested, ids, start, end):
    result = {}
    skipped = []
    partial = set()
    consecutive_errors = 0
    for schedule in requested:
        if schedule not in ids:
            continue
        try:
            result[schedule], incomplete = collect(client, schedule, start, end)
            if incomplete:
                partial.add(schedule)
        except ScheduleError as exc:
            skipped.append(schedule)
            consecutive_errors += 1
            print(f"ПРОПУСК: {exc}; без повторного запроса", flush=True)
            if consecutive_errors >= 2 or len(skipped) >= 3:
                raise StopUpdate("Повторные HTTP 500: запросы прекращены, старый XML сохранён") from exc
            print("Пауза 60 секунд после ошибки сервера", flush=True)
            time.sleep(60)
        else:
            consecutive_errors = 0
    return result, skipped, partial

def main():
    if os.environ.get("MOBIKINO_ALLOWED") != "yes":
        print("Обновление выключено: необходимо разрешение поставщика на автоматический доступ.")
        return 0
    mode = os.environ.get("MOBIKINO_MODE", "pilot")
    if mode not in ("pilot", "all"):
        raise StopUpdate("MOBIKINO_MODE должен быть pilot или all")
    channels = json.loads((ROOT / "channels.json").read_text(encoding="utf-8"))
    ids = set(c["schedule_id"] for c in channels if c["schedule_id"])
    requested = list(PILOT) if mode == "pilot" else sorted(ids)
    selected = [c for c in channels if c["schedule_id"] and c["schedule_id"] in requested]
    path = ROOT / "epg.xml"
    previous = ET.parse(path).getroot() if path.exists() else None
    start, end = window(datetime.now(YEREVAN))
    client = Client()
    result, skipped, partial = collect_all(client, requested, ids, start, end)
    if not any(result.values()):
        raise StopUpdate("Источник не вернул новых передач; старый EPG сохранён")
    # The pilot must not accidentally remove non-pilot channels from an older full feed.
    if mode == "pilot" and previous is not None:
        old_ids = {c.get("id") for c in previous.findall("channel")}
        selected = [c for c in channels if c in selected or "mobikino."+c["id"] in old_ids]
    root = build(selected, result, previous, start, end, partial)
    atomic_write(root, path)
    with_programme = {p.get("channel") for p in root.findall("programme")}
    print(f"Готово: {len(with_programme)} из {len(selected)} каналов с передачами, {len(root.findall('programme'))} передач, {client.requests} запросов")
    if skipped:
        print("Пропущены расписания (HTTP 500): " + ", ".join(skipped))
    if partial:
        print("Неполные расписания: " + ", ".join(sorted(partial)))

if __name__ == "__main__":
    try:
        sys.exit(main())
    except (StopUpdate, OSError, ValueError, KeyError, TypeError, ET.ParseError) as exc:
        print(f"ОСТАНОВКА: {exc}", file=sys.stderr)
        sys.exit(1)
