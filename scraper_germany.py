#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Monthly complete baseline; read-only probes for alternative queries."""
import argparse
import html
import xml.etree.ElementTree as ET
import os
import json
import math
import time
import random
import hashlib
import datetime

import requests

# LibreSSL-Warnung von urllib3 unter macOS/Python 3.9 unterdruecken.
# Sie ist harmlos, macht die Logs aber unlesbar.
try:
    import urllib3
    urllib3.disable_warnings()
except ImportError:
    pass

# ============================================================
# KONFIGURATION
# ============================================================

LAT_START, LAT_END = 47.0, 55.2
LON_START, LON_END = 5.5, 15.5

# Hoehe eines Breitenstreifens in Grad.
# 0.6 -> 14 Streifen ueber Deutschland, je ca. 67 km hoch und 700 km breit.
# Grosszuegiger als noetig waere schneller, riskiert aber Server-Timeouts.
STRIP_HEIGHT = 0.6

SEARCH_RADIUS_METERS = 300
OUTPUT_FILENAME = "data.json"
CACHE_DIR = ".cache_overpass"
CACHE_TTL_HOURS = 72
ENDPOINT = 'https://overpass-api.de/api/interpreter'
# Pflichtangabe. Ohne UA: 406 (overpass-api.de) bzw. 429 (nginx-Instanzen).
USER_AGENT = (
    "ladestoppfinder/4.0 (monatlicher OSM-Datenabgleich; "
    "+https://github.com/b-dx2/ladestoppfinder)"
)

QUERY_TIMEOUT = 300         # Overpass-seitig - grosse Streifen brauchen Zeit
HTTP_TIMEOUT = (20, 360)    # (connect, read) - muss ueber QUERY_TIMEOUT liegen
MAX_RETRIES = 2
MAX_PAUSE = 120.0
PAUSE_BETWEEN_STRIPS = 8.0  # bewusst grosszuegig, es sind ja nur ~14 Requests

FOOD_REGEX = (
    "McDonald|Burger King|Lounge|World|Hub|Tegut|Rewe|Porsche|Audi|"
    "Seed|KFC|Kentucky|Subway|Nordsee"
)

# ============================================================
# DEFINITIONEN (unveraendert)
# ============================================================

ALLOWED_CHARGERS = {
    "tesla":   {"name": "Tesla Supercharger", "class": "bg-tesla"},
    "ionity":  {"name": "IONITY", "class": "bg-ionity"},
    "enbw":    {"name": "EnBW", "class": "bg-enbw"},
    "fastned": {"name": "Fastned", "class": "bg-fastned"},
    "allego":  {"name": "Allego", "class": "bg-allego"},
    "aral":    {"name": "Aral pulse", "class": "bg-aral"},
    "pulse":   {"name": "Aral pulse", "class": "bg-aral"},
}

ALLOWED_FOOD = {
    "mcdonald":    {"name": "McDonald's", "class": "bg-mcd"},
    "burger king": {"name": "Burger King", "class": "bg-bk"},
    "kfc":         {"name": "KFC", "class": "bg-kfc"},
    "kentucky":    {"name": "KFC", "class": "bg-kfc"},
    "subway":      {"name": "Subway", "class": "bg-subway"},
    "nordsee":     {"name": "Nordsee", "class": "bg-nordsee"},
    "lounge":      {"name": "Lounge / Shop", "class": "bg-purple-600"},
}

LOUNGE_KEYWORDS = [
    "bk world",
    "audi charging hub", "audi charging",
    "porsche",
    "seed & greet", "seed&greet",
    "charging hub",
    "rewe ready", "rewe to go", "tegut",
]

# ============================================================
# HTTP-LAYER
# ============================================================

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
})

def utc():
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(t):
    return t.strftime('%Y-%m-%dT%H:%M:%SZ')


def fetch(query, xml=False):
    for attempt in range(MAX_RETRIES):
        res = None
        delay = 20 * (attempt + 1)
        try:
            res = SESSION.post(ENDPOINT, data={'data': query}, timeout=HTTP_TIMEOUT,
                               headers={'Accept': 'application/xml' if xml else 'application/json'})
            print('HTTP', res.status_code, 'attempt', attempt + 1, flush=True)
            if res.status_code == 200:
                if xml:
                    root = ET.fromstring(res.content)
                    if root.tag != 'osm' or root.find('.//remark') is not None or root.find('meta') is None:
                        raise ValueError('Invalid adiff')
                    return root
                body = res.json()
                if not isinstance(body, dict) or body.get('remark') or not isinstance(body.get('elements'), list):
                    raise ValueError('Incomplete Overpass result')
                base = body['osm3s']['timestamp_osm_base']
                if not stamp(utc()-datetime.timedelta(hours=24)) <= base <= stamp(utc()+datetime.timedelta(minutes=10)):
                    raise ValueError('Unexpected OSM timestamp')
                return {'base': base, 'checked': stamp(utc()), 'rows': [compact(x) for x in body['elements']]}
            if res.status_code == 429:
                retry = res.headers.get('Retry-After', '')
                if retry.isdigit():
                    delay = max(delay, int(retry))
                if delay > MAX_PAUSE:
                    raise RuntimeError('Rate limited; resume later')
            elif res.status_code not in (502, 503, 504):
                res.raise_for_status()
        except requests.HTTPError:
            raise
        except (requests.ConnectionError, requests.Timeout, ValueError, KeyError, ET.ParseError) as exc:
            print('Rejected:', type(exc).__name__, flush=True)
        if attempt + 1 < MAX_RETRIES:
            time.sleep(delay + random.random()*4)
    if getattr(res, 'status_code', None) in (502, 504):
        raise TimeoutError('Overpass gateway error')
    raise RuntimeError('No trustworthy response; resume later')


def compact(el):
    lat, lon = get_coords(el)
    if lat is None or lon is None or el['type'] not in ('node', 'way', 'relation'):
        raise ValueError('Invalid geometry')
    return dict(type=el['type'], id=el['id'], version=el['version'], timestamp=el['timestamp'],
                lat=lat, lon=lon, tags={k:v for k,v in el['tags'].items()
                if k in ('name','operator','network','brand','amenity','shop','addr:city')})


def save(path, value):
    with open(path+'.tmp', 'w', encoding='utf8') as out:
        json.dump(value, out, ensure_ascii=False, sort_keys=True,
                  separators=(',', ':'), allow_nan=False)
    os.replace(path+'.tmp', path)


PUBLISHED = ('lat', 'lon', 'charger_id', 'food_id', 'title', 'badge_class',
             'note', 'popup_name', 'description', 'unique_id')


def lean(match):
    """Nur die Felder, die die Karte im Browser braucht."""
    return {k: match[k] for k in PUBLISHED if k in match}


def slim(entity):
    """Laufzeitfelder, die sich pro Durchlauf aendern, gehoeren nicht ins Register."""
    return {k: v for k, v in entity.items() if k not in ('region', 'osm_base')}


def load(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding='utf8') as src:
        return json.load(src)


def get_coords(element):
    if "center" in element:
        return element["center"]["lat"], element["center"]["lon"]
    if "lat" in element and "lon" in element:
        return element["lat"], element["lon"]
    return None, None


def calculate_distance(lat1, lon1, lat2, lon2):
    R = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin(math.radians(lat2 - lat1) / 2) ** 2
         + math.cos(phi1) * math.cos(phi2)
         * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def build_query(bbox_str, nearby=False):
    query = f"""[out:json][timeout:{QUERY_TIMEOUT}];
(
  nwr["amenity"="charging_station"]({bbox_str});
  nwr["amenity"~"^(fast_food|restaurant|cafe|lounge|vending_machine)$"]["name"~"{FOOD_REGEX}",i]({bbox_str});
  nwr["shop"~"^(kiosk|convenience)$"]["name"~"{FOOD_REGEX}",i]({bbox_str});
);
out meta center qt;"""
    if nearby:
        query = query.replace(f'  nwr["amenity"="charging_station"]({bbox_str});', '')
        query = query.replace(');\nout', ')->.food;\n(.food; nwr["amenity"="charging_station"](around.food:400););\nout')
    return query


# ============================================================
# AUSWERTUNG (Logik identisch zur Ursprungsversion)
# ============================================================

def classify(elements, chargers, restaurants):
    """Sortiert Elemente in die uebergebenen Listen ein."""
    for el in elements:
        tags = el.get("tags", {})
        name = tags.get("name", "Unbekannt")

        strong_search = " ".join([
            tags.get("brand", ""), tags.get("operator", ""), tags.get("network", "")
        ]).lower()
        weak_search = (name or "").lower()
        full_search = (weak_search + " " + strong_search).strip()

        is_poi = (
            tags.get("amenity") in
            ["fast_food", "restaurant", "cafe", "lounge", "vending_machine"]
            or tags.get("shop") in ["kiosk", "convenience"]
        )

        if is_poi:
            config = fid = None

            for kw in LOUNGE_KEYWORDS:
                if kw in full_search:
                    config, fid = ALLOWED_FOOD["lounge"], "lounge"
                    break

            if not config:
                for k, c in ALLOWED_FOOD.items():
                    if k != "lounge" and k in full_search:
                        config, fid = c, k
                        if k == "kentucky":
                            fid = "kfc"
                        break

            if config:
                el["clean_info"] = config
                el["id_key"] = fid
                restaurants.append(el)

        elif tags.get("amenity") == "charging_station":
            config = fid = None

            for k, c in ALLOWED_CHARGERS.items():
                if k in strong_search:
                    config, fid = c, ("aral" if k == "pulse" else k)
                    break

            if not config:
                if "supercharger" in weak_search:
                    config, fid = ALLOWED_CHARGERS["tesla"], "tesla"
                else:
                    for k, c in ALLOWED_CHARGERS.items():
                        if k in weak_search:
                            config, fid = c, ("aral" if k == "pulse" else k)
                            break

            if not config:
                continue

            display_name = name
            if "Unbekannt" in display_name:
                display_name = (tags.get("brand") or tags.get("operator")
                                or config["name"])
                city = tags.get("addr:city")
                if city:
                    display_name = f"{display_name} ({city})"

            el["clean_info"] = dict(config, name=display_name)
            el["id_key"] = fid
            chargers.append(el)


def deduplicate(chargers):
    """
    Entfernt Ladepunkte desselben Anbieters innerhalb von 30 m.
    Gitter-basiert statt paarweise - bei bundesweiten Daten waere der
    urspruengliche O(n^2)-Vergleich sonst nicht mehr handhabbar.
    """
    seen = {}
    result = []
    # ~0.0005 Grad entsprechen rund 40 m Breitengrad-Abstand.
    for el in chargers:
        lat, lon = get_coords(el)
        if lat is None:
            continue
        cell = (el["id_key"], round(lat / 0.0005), round(lon / 0.0008))
        neighbours = []
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                neighbours.extend(seen.get((cell[0], cell[1] + dy, cell[2] + dx), []))

        if any(calculate_distance(lat, lon, o[0], o[1]) < 30 for o in neighbours):
            continue

        seen.setdefault(cell, []).append((lat, lon))
        result.append(el)
    return result


def match_pairs(chargers, restaurants):
    """
    Ordnet jedem Ladepunkt das naechstgelegene passende Lokal zu.
    Restaurants werden vorab in ein Raster einsortiert, damit nicht jeder
    Ladepunkt gegen alle Lokale geprueft werden muss.
    """
    grid = {}
    for r in restaurants:
        lat, lon = get_coords(r)
        if lat is None:
            continue
        grid.setdefault((round(lat / 0.01), round(lon / 0.015)), []).append((lat, lon, r))

    matches = []
    for c in chargers:
        c_lat, c_lon = get_coords(c)
        if c_lat is None:
            continue

        cy, cx = round(c_lat / 0.01), round(c_lon / 0.015)
        best_food, closest = None, float("inf")

        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for r_lat, r_lon, r in grid.get((cy + dy, cx + dx), []):
                    dist = calculate_distance(c_lat, c_lon, r_lat, r_lon)
                    if dist <= SEARCH_RADIUS_METERS and dist < closest:
                        closest, best_food = dist, r

        if not best_food:
            continue

        food_name = best_food.get("tags", {}).get(
            "name", best_food["clean_info"]["name"])
        charger_name = c["clean_info"]["name"]

        matches.append({
            "charger_osm": reference(c), "food_osm": reference(best_food),
            "lat": c_lat,
            "lon": c_lon,
            "charger_id": c["id_key"],
            "food_id": best_food["id_key"].replace(" ", "-"),
            "title": charger_name,
            "badge_class": c["clean_info"]["class"],
            "note": f"{int(closest)}m zu {food_name}",
            "popup_name": charger_name,
            "description": (
                f"<div style='margin-bottom:4px; font-weight:bold; "
                f"font-size:1.1em; color:var(--charger-color)'>{html.escape(charger_name)}</div>"
                f"<div style='display:flex; align-items:center; gap:5px; "
                f"margin-top:5px;'><span>&#127869;</span>"
                f"<span style='font-weight:600;'>{html.escape(food_name)}</span></div>"
                f"<div style='font-size:0.85em; color:#666; margin-top:2px;'>"
                f"Entfernung: {int(closest)}m</div>"
            ),
            "unique_id": f"{c.get('type')}{c.get('id')}_"
                         f"{best_food.get('type')}{best_food.get('id')}",
        })

    return matches


# ============================================================
# HAUPTPROGRAMM
# ============================================================

def build_strips():
    strips = []
    lat = LAT_START
    while lat < LAT_END:
        top = min(round(lat + STRIP_HEIGHT, 4), LAT_END)
        strips.append((round(lat, 4), LON_START, top, LON_END))
        lat = top
    return strips


def key(el):
    return el['type'] + str(el['id'])


def reference(el):
    return {k: el.get(k) for k in ('type','id','timestamp','version','last_verified','state')}


def groups(rows):
    c, f = [], []
    classify(rows, c, f)
    return c, f


def pairs(c, f):
    return match_pairs(deduplicate(sorted(c, key=key)), sorted(f, key=key))


def strip(box, depth=0):
    query = build_query(','.join(map(str, box)))
    path = os.path.join(CACHE_DIR, hashlib.sha256(query.encode()).hexdigest()+'.json')
    try:
        cached = load(path, {})
        if cached.get('rows') and cached['checked'] > stamp(utc()-datetime.timedelta(hours=CACHE_TTL_HOURS)):
            print('Cache', box)
            return [dict(cached, path=path)]
    except (ValueError, KeyError):
        pass
    try:
        result = fetch(query)
    except TimeoutError:
        if depth >= 1:
            raise
        south, west, north, east = box
        mid = (west+east)/2
        return strip((south,west,north,mid),1) + strip((south,mid,north,east),1)
    if not result["rows"]:
        raise RuntimeError("Empty area result")
    save(path, result)
    time.sleep(PAUSE_BETWEEN_STRIPS)
    return [dict(result, path=path)]


def legacy_snapshot(previous, output):
    # Only compare stops. Neither OSM identity nor historical verification is implied.
    from collections import Counter, defaultdict
    index = defaultdict(list)
    for m in output:
        index[m['charger_id'], m['food_id']].append(m)
    records = []
    for p in previous:
        record = {k:p.get(k) for k in ('lat','lon','charger_id','food_id','title','note')}
        candidates = [m['unique_id'] for m in index[p['charger_id'],p['food_id']]
                      if calculate_distance(p['lat'],p['lon'],m['lat'],m['lon']) <= 30]
        record['candidates'] = candidates
        records.append(record)
    uses = Counter(uid for r in records for uid in r['candidates'])
    for r in records:
        ids = r['candidates']
        r['comparison'] = ('unmatched' if not ids else 'possible_match'
                           if len(ids)==1 and uses[ids[0]]==1 else 'ambiguous')
    return {'source':'data.json','commit':os.getenv('GITHUB_SHA'), 'stops':records,
            'summary':dict(Counter(r['comparison'] for r in records))}


def baseline():
    old = load('registry.json', {'entities':{}, 'counts':{}})
    previous = load(OUTPUT_FILENAME, [])
    os.makedirs(CACHE_DIR, exist_ok=True)
    seen, counts, events = {}, {}, []
    for box in build_strips():
        label = ','.join(map(str,box))
        print('Region', label, flush=True)
        chunks = strip(box)
        rows = {}
        for chunk in sorted(chunks, key=lambda x:x['base']):
            for el in chunk['rows']:
                rows[key(el)] = dict(el, last_verified=chunk['checked'], osm_base=chunk['base'])
        c,f = groups(rows.values())
        counts[label] = [len(c),len(f)]
        if any(n < max(1, prev*.7) for n,prev in zip(counts[label],old['counts'].get(label,[0,0]))):
            for chunk in chunks:
                if 'path' in chunk:
                    os.remove(chunk['path'])
            raise RuntimeError('Suspicious regional counts: '+label)
        for kind, items in [('charger', c), ('food', f)]:
            for el in items:
                uid = key(el)
                if uid not in seen or seen[uid]['osm_base'] < el['osm_base']:
                    seen[uid] = dict(el, kind=kind, region=label)
    registry = old['entities']
    now = stamp(utc())
    for uid, el in seen.items():
        prev = registry.get(uid)
        if prev and (el['last_verified'] < prev['last_verified']
                     or el['version'] < prev['version']):
            raise RuntimeError('Stale data: '+uid)
        if not prev or prev['state'] != 'active' or prev['version'] != el['version']:
            event = 'new' if not prev else ('returned' if prev['state'] != 'active' else 'updated')
            events.append([uid,event])
        el.update(first_seen=prev['first_seen'] if prev else el['last_verified'], state='active')
        registry[uid] = el
    for uid in registry.keys() - seen.keys():
        el = registry[uid]
        if el['state'] == 'active':
            el.update(state='missing', missing_since=now)
            events.append([uid,'missing'])
        elif el['state']=='missing' and el['missing_since'] < stamp(utc()-datetime.timedelta(days=7)):
            el.update(state='inactive')
            events.append([uid,'inactive'])
    def live(kind):
        return [e for e in registry.values() if e['kind']==kind and e['state']!='inactive']
    output = [lean(m) for m in pairs(live('charger'), live('food'))]
    if not output or len(output) < .85*len(previous):
        raise RuntimeError('Unexpected map size')
    legacy = old.get('legacy')
    if legacy is None and not old.get('completed'):
        legacy = legacy_snapshot(previous, output)
        print('Altbestand:', legacy['summary'])
        if len(previous) >= 100 and legacy['summary'].get('unmatched',0) > .2*len(previous):
            raise RuntimeError('Mehr als 20 Prozent der bisherigen Stopps ohne Vergleichstreffer')
    saved = {uid: slim(el) for uid, el in registry.items()}
    save('registry.json',dict(entities=saved, counts=counts, completed=now, legacy=legacy))
    save('changelog.json',dict(at=now, events=sorted(events)))
    save(OUTPUT_FILENAME,output)
    months = 'Januar Februar M\u00e4rz April Mai Juni Juli August September Oktober November Dezember'.split()
    with open('meta.js','w', encoding='utf8') as out:
        out.write(f'const standDaten = "{months[utc().month-1]} {utc().year}";')
    stats = f'{len(output)} Stopps ({len(output)-len(previous):+d}); OSM-Objekte: '
    stats += ', '.join(f'{sum(v==k for _,v in events)} {name}' for k,name in
                       [('new','neu'),('missing','unklar'),('inactive','inaktiv'),('returned','zurueck')])
    if not old.get('completed'):
        stats = f"Erstaufnahme: {len(output)} Stopps, {len(registry)} OSM-Objekte; Altbestand: {legacy['summary']}"
    print(stats)
    if os.getenv('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a') as out:
            print('stats_msg='+stats,file=out)


def publish():
    """Ausgabe aus dem Register neu erzeugen - ohne Netzzugriff, ohne Auswahl zu aendern."""
    reg = load('registry.json', {})
    entities = reg.get('entities') or {}
    if not entities:
        raise RuntimeError('Kein Register vorhanden')
    previous = load(OUTPUT_FILENAME, [])

    def live(kind):
        return [e for e, v in entities.items() if v['kind'] == kind and v['state'] != 'inactive']

    active = {k: [entities[e] for e in live(k)] for k in ('charger', 'food')}
    output = [lean(m) for m in pairs(active['charger'], active['food'])]
    if not output:
        raise RuntimeError('Leere Ausgabe')
    if previous and len(output) != len(previous):
        raise RuntimeError(f'Abweichung zur bisherigen Karte: {len(previous)} -> {len(output)}')
    reg['entities'] = {uid: slim(el) for uid, el in entities.items()}
    save('registry.json', reg)
    save(OUTPUT_FILENAME, output)
    print(f'{len(output)} Stopps, {len(entities)} OSM-Objekte')
    if os.getenv('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            print(f'stats_msg=Ausgabe neu erzeugt: {len(output)} Stopps', file=out)


# Compare only, never publish a different selection based on an untested filter.
def smoke():
    box = '52.49,13.32,52.55,13.45'
    samples = []
    for nearby in (False, True):
        start = time.monotonic()
        result = fetch(build_query(box, nearby))
        print("Sekunden:", round(time.monotonic()-start,2))
        c,f = groups(result['rows'])
        found = {m['unique_id'] for m in pairs(c,f) if 52.49<=m['lat']<=52.55 and 13.32<=m['lon']<=13.45}
        print('nearby',nearby,'objects',len(result['rows']),'chargers',len(c),'food',len(f),'matches',len(found))
        samples.append(found)
        if not nearby:
            time.sleep(8)
    if not samples[0] or samples[0] != samples[1]:
        raise RuntimeError('Empty or inconsistent comparison')


def audit():
    # adiff delete can mean a filter change. Do not infer a real closure.
    entities = load('registry.json', {'entities':{}})['entities']
    if not entities:
        print('No baseline yet')
        return
    until = utc()-datetime.timedelta(hours=1)
    since = until-datetime.timedelta(days=7)
    food = sorted((e for e in entities.values() if e['kind']=='food' and e['state']!='inactive'),key=key)
    changes = []
    for i in range(0,len(food),500):
        selectors = []
        for kind in ('node','way','relation'):
            ids = [str(e['id']) for e in food[i:i+500] if e['type']==kind]
            if ids:
                selectors.append(f'{kind}(id:{",".join(ids)});')
        query = f'[out:xml][timeout:120][adiff:"{stamp(since)}","{stamp(until)}"];({"".join(selectors)});out meta center;'
        root = fetch(query, xml=True)
        for action in root.findall('action'):
            obj = next(x for x in action.iter() if x.tag in ('node','way','relation'))
            changes.append(action.attrib['type']+' '+obj.tag+str(int(obj.attrib['id'])))
        time.sleep(8)
    print('OSM changes:',changes)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as out:
            print('### OSM-Pruefliste (keine Schliessungsbestaetigung)',len(changes),file=out)
            for change in changes:
                print('-',change,file=out)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', nargs='?',
                        choices=['baseline', 'smoke', 'audit', 'publish'], default='baseline')
    mode = parser.parse_args().mode
    {'baseline': baseline, 'smoke': smoke, 'audit': audit, 'publish': publish}[mode]()
