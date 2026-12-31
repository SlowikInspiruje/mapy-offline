#!/usr/bin/env python3
"""Mapy offline całych regionów (SunTimer i inne aplikacje autora): dowolny kraj z Geofabrik → pliki PMTiles i spis index.json.

  python3 regions.py build pl sk          pobierz, zbuduj, potnij, sprawdź i dopisz do spisu (kod kraju albo nazwa z Geofabrik, np. austria)
  python3 regions.py check [--previous F] sprawdź gotowe pliki (sumy, `pmtiles verify`, kafelki na stykach; F = poprzedni spis)
  python3 regions.py index [--previous F] złóż spis z wyników krajów
  python3 regions.py list [--json]        kraje z tabeli COUNTRIES
  python3 regions.py remote | prune       tylko GitHub Actions (maps.yml): czy wydania mają wszystkie pliki ze spisu; kasowanie starych wydań

Kafelki: Planetiler, schemat OpenMapTiles jak w OpenFreeMap (źródło `saved` w MapStyle.kt), przybliżenia 6–14, warstwy LAYERS,
nazwy `name`, `name:latin`, `name:pl`, `name:en`, uzupełnione z Wikidanych jak w OpenFreeMap. Cięcie: `pmtiles extract --region`, całe kafelki przecinające region, więc na styku
regionów ten sam kafelek jest w obu plikach. Granice: OpenStreetMap, z tego samego pliku co mapa.

Podział: źródło do WHOLE_MB → jeden plik na kraj; większe → jednostki administracyjne (admin_level 4, a gdy nie pokrywają kraju: 3, 5, 6).
Wyjątki w COUNTRIES. Plik musi być mniejszy niż MAX_BYTES (limit GitHuba: 2 GiB).

Folder roboczy: $REGIONS_DIR (domyślnie ~/Library/Caches/SunTimer-data/regions), wyniki w out/. Zmienne: MIN_FREE_GB (40; poniżej budowa
się zatrzymuje), THREADS (2), HEAP (2g), TIGHT=1 (mało dysku: źródło kasowane zaraz po odczycie). Biblioteki i programy (wersje niżej)
skrypt pobiera sam do folderu roboczego; Java 25+ z JAVA_HOME albo z Tools/java.sh.

index.json (UTF-8):
  format      1; aplikacja pomija spis o wyższym numerze
  version     wersja spisu = nazwa wydania, np. "2026-12-30"
  osm         najświeższa data danych OpenStreetMap w spisie
  attribution podpis wymagany na mapie
  minzoom, maxzoom, schema
  regions     płaska lista, rodzic zawsze przed dziećmi:
    id        stały, np. "pl", "pl-mazowieckie", "gb-england"
    parent    id rodzica albo null (kraj); country – kod ISO 3166-1
    name      {"pl", "en"}; relation – numer granicy w OpenStreetMap (po nim skrypt zachowuje id, gdy zmieni się nazwa)
    osm       data danych; bbox [zachód, południe, wschód, północ]
    bytes     wielkość; przy wpisie bez `file` suma wszystkich części
    file      ścieżka względem adresu spisu, np. "2026-12-30/pl-mazowieckie.pmtiles"; brak = tylko grupa, mapą są jej dzieci
    sha256    suma pliku
    outline   obrys co ok. 250 m: lista pierścieni „encoded polyline” (Google) z dokładnością 3 miejsc po przecinku, kolejność szer., dł.;
              wnętrze według reguły parzystości (pierścień w pierścieniu = dziura)
  Nowsza mapa = inne `sha256` i późniejsze `osm` niż w zapisanym pliku.
"""
import argparse, datetime, gzip, hashlib, json, math, os, platform, random, re, shutil, struct, subprocess, sys, threading, time, unicodedata
HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.abspath(os.path.expanduser(os.environ.get('REGIONS_DIR', '~/Library/Caches/SunTimer-data/regions'))); OUT = f'{WORK}/out'
NEEDS = ['shapely==2.0.7', 'osmium==4.4.0', 'numpy==2.0.2']
try: import numpy as np, osmium, shapely
except ImportError:
    # pierwsze uruchomienie: własne biblioteki w folderze roboczym, nic globalnie
    py = f'{WORK}/venv/bin/python'
    if os.environ.get('REGIONS_VENV'): sys.exit('error: nie udało się przygotować bibliotek: ' + ' '.join(NEEDS))
    if not os.path.exists(py): subprocess.run([sys.executable, '-m', 'venv', f'{WORK}/venv'], check=True)
    if subprocess.run([py, '-c', 'import numpy, osmium, shapely'], capture_output=True).returncode: subprocess.run([py, '-m', 'pip', '-q', 'install', *NEEDS], check=True)
    os.execve(py, [py, os.path.abspath(__file__), *sys.argv[1:]], {**os.environ, 'REGIONS_VENV': '1'})
from shapely.geometry import LineString, MultiLineString, MultiPolygon, Polygon, mapping
from shapely.ops import linemerge, polygonize, unary_union

LAYERS = 'landcover,landuse,waterway,water,building,transportation,boundary,water_name,transportation_name,mountain_peak,place'     # używane w MapStyle.kt
MIN_ZOOM, MAX_ZOOM = 6, 14
WHOLE_MB = 600; MAX_BYTES = 1_900_000_000
OUTLINE_KM = 0.25; EDGE_KM = 0.35; SMALL_KM2 = 1.0; GAP_KM = 50      # uproszczenie obrysu, zapas przy cięciu, najmniejsza wyspa lub dziura w obrysie, najdłuższa luka w granicy do domknięcia
ATTRIBUTION = '© OpenMapTiles © OpenStreetMap contributors'
MIN_FREE = float(os.environ.get('MIN_FREE_GB', 40)) * 1e9; THREADS = os.environ.get('THREADS', '2'); HEAP = os.environ.get('HEAP', '2g'); TIGHT = os.environ.get('TIGHT') == '1'

# Kraje w spisie: kod ISO → źródło Geofabrik i wyjątki. level – poziom podziału, deeper – część dzielona dalej (poziom albo numery relacji), parts – ile ma być części (inna liczba = błąd, żaden region nie znika po cichu), trim – słowa pomijane w nazwie i id, trim_id – tylko w id, slug – z której nazwy powstaje id, names – polskie nazwy, których nie ma w OSM,
# passes – na ile podejść budować, gdy mało dysku (TIGHT=1).
COUNTRIES = {
    'PL': dict(source='poland', parts=16, trim=r'^województwo '),
    'CZ': dict(source='czech-republic', parts=14, trim_id=r'^Hlavní město | kraj$|^Kraj '),
    'SK': dict(source='slovakia'), 'LT': dict(source='lithuania'), 'LV': dict(source='latvia'), 'EE': dict(source='estonia'), 'GR': dict(source='greece'),
    'IT': dict(source='italy', level=4, parts=20),
    # Anglia: dziewięć regionów statystycznych (NUTS 1, relacje); poziom 5 w OSM to związki gmin, które nie pokrywają kraju
    'GB': dict(source='united-kingdom', level=4, slug='name:en', parts=12, deeper={'GB-ENG': [151164, 151261, 151012, 151279, 151283, 151336, 175342, 151304, 151339]},
        names={151164: 'Północno-wschodnia Anglia', 151261: 'Północno-zachodnia Anglia', 151336: 'Wschodnia Anglia', 175342: 'Wielki Londyn', 151304: 'Południowo-wschodnia Anglia', 151339: 'Południowo-zachodnia Anglia'}),
    'IE': dict(source='ireland-and-northern-ireland'),
    'DE': dict(source='germany', level=4, parts=16, passes=6),
    'BD': dict(source='bangladesh'),
    'IN': dict(source='india', level=4, parts=36, slug='name:en'),
}
TOOLS = {
    'planetiler.jar': ('https://github.com/onthegomap/planetiler/releases/download/v0.12.0/planetiler.jar', 'ac28bc89eeca0067519fcb98996a6b4ed662e1c0cd3afdb2952e7174c19f6352'),
    'Darwin-arm64': ('https://github.com/protomaps/go-pmtiles/releases/download/v1.31.2/go-pmtiles-1.31.2_Darwin_arm64.zip', '40528f7f616fcbf91207cd48c8fc023d213f6d86c0cbf1f748732803d1880f3d'),
    'Darwin-x86_64': ('https://github.com/protomaps/go-pmtiles/releases/download/v1.31.2/go-pmtiles-1.31.2_Darwin_x86_64.zip', '1f0dc02eee6c58312dd6c509faee1b5c32f0596568af1bf51f1b034e7a88a65b'),
    'Linux-x86_64': ('https://github.com/protomaps/go-pmtiles/releases/download/v1.31.2/go-pmtiles_1.31.2_Linux_x86_64.tar.gz', '3ed7dbf4ec2e6dfe5e25b6f70d1ffc932729f93c86db353bf514dd71010a312f'),
    'Linux-aarch64': ('https://github.com/protomaps/go-pmtiles/releases/download/v1.31.2/go-pmtiles_1.31.2_Linux_arm64.tar.gz', 'f8bd47e7ea866863489cad588fbaf2f31f42e5821f7a03f009b3769f05801cb1'),
}

def log(*a): print(datetime.datetime.now().strftime('%H:%M:%S'), *a, flush=True)
def fail(text): raise SystemExit('error: ' + text)
def digest(path, kind='sha256'):
    h = hashlib.new(kind)
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 22), b''): h.update(b)
    return h.hexdigest()
def save(path, data, **kw):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.part', 'w', encoding='utf-8') as f: json.dump(data, f, ensure_ascii=False, **kw)
    os.replace(path + '.part', path)
def load(path): return json.load(open(path, encoding='utf-8'))
def used(*paths):
    """Zajęte miejsce na dysku (pliki rzadkie liczone tak, jak naprawdę zajmują)."""
    total = 0
    for p in paths:
        for f in [p] if os.path.isfile(p) else (os.path.join(d, n) for d, _, names in os.walk(p) for n in names):
            try: total += os.stat(f).st_blocks * 512
            except OSError: pass
    return total

# ---------------------------------------------------------------- programy i źródła
class Meter:
    """Uruchamia programy z niskim priorytetem, mierzy szczyt pamięci i dysku, pilnuje wolnego miejsca."""
    def __init__(self, paths): self.paths = paths; self.disk = 0; self.memory = 0; self.free = shutil.disk_usage(WORK).free; self.start = time.time()
    def sample(self): self.disk = max(self.disk, used(*self.paths)); self.free = min(self.free, shutil.disk_usage(WORK).free)
    def run(self, cmd, logfile):
        self.sample()
        if self.free < MIN_FREE: fail(f'za mało miejsca na dysku: {self.free / 1e9:.0f} GB wolnego, próg {MIN_FREE / 1e9:.0f} GB')
        with open(logfile, 'a', encoding='utf-8') as out:
            # stdin musi istnieć: bez niego Java w tle nie łączy się z siecią („Bad file descriptor”)
            p = subprocess.Popen(['nice', '-n', '19', *cmd], stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=WORK); done = threading.Event(); low = []
            def guard():
                while not done.wait(3):
                    self.sample()
                    if self.free < MIN_FREE and not low: low.append(1); p.terminate()
            t = threading.Thread(target=guard); t.start()
            try: _, status, usage = os.wait4(p.pid, 0); p.returncode = os.waitstatus_to_exitcode(status) if hasattr(os, 'waitstatus_to_exitcode') else status
            except BaseException: p.kill(); raise
            finally: done.set(); t.join()
        self.sample(); self.memory = max(self.memory, usage.ru_maxrss * (1 if sys.platform == 'darwin' else 1024))
        if low: fail(f'zatrzymano: wolne miejsce spadło poniżej {MIN_FREE / 1e9:.0f} GB')
        if p.returncode: fail(f'{os.path.basename(cmd[0])}: kod {p.returncode}, dziennik {logfile}')

def fetch(url, path, size=None):
    """
    Pobiera ze wznawianiem. Kod 0 z curla nie wystarcza (bywa też po błędzie 404): plik musi istnieć i mieć długość [size], gdy ją znamy.
    Geofabrik ma kilka serwerów, a przy publikacji część z nich prawie nic nie wysyła: poniżej 1 MB/s przez pół minuty łączymy się od nowa, zwykle już z innym.
    """
    if os.path.exists(path): return
    os.makedirs(os.path.dirname(path), exist_ok=True); part = path + '.part'; have = lambda: os.path.getsize(part) if os.path.exists(part) else 0; idle = 0; code = 0
    while idle < 10:
        if size and have() > size: os.remove(part)
        start = have()
        # bez --retry: curl przy ponowieniu kasuje to, co pobrał, a tutaj każda próba zaczyna od końca poprzedniej
        if not size or start < size: code = subprocess.run(['curl', '-fsSL', '--connect-timeout', '15', '--speed-limit', '1000000' if size and idle < 6 else '10000', '--speed-time', '30', '-C', '-', '-o', part, url], stdin=subprocess.DEVNULL).returncode
        if have() and (have() == size if size else code == 0): os.replace(part, path); return
        idle = 0 if have() > start + 1e6 else idle + 1; log(f'pobieranie przerwane (kod {code}, {have() / 1e6:.0f} z {size / 1e6 if size else 0:.0f} MB), łączę się ponownie'); time.sleep(min(60, 2 + 10 * idle))
    fail('nie udało się pobrać ' + url)
def tool(name):
    key = name if name in TOOLS else f'{platform.system()}-{platform.machine()}'; path = f'{WORK}/bin/{name}'
    if os.path.exists(path): return path
    if key not in TOOLS: fail(f'brak {name} dla {key}')
    url, want = TOOLS[key]; got = path if key == name else f'{WORK}/bin/{os.path.basename(url)}'; fetch(url, got + '.new')
    if digest(got + '.new') != want: os.remove(got + '.new'); fail(f'zła suma pliku {url}')
    if key == name: os.replace(got + '.new', path)
    else:
        box = f'{WORK}/bin/unpack'; os.makedirs(box, exist_ok=True); os.replace(got + '.new', got); shutil.unpack_archive(got, box); os.replace(f'{box}/{name}', path); shutil.rmtree(box); os.remove(got); os.chmod(path, 0o755)
    return path
def java():
    script = f'{HERE}/../java.sh'
    home = subprocess.run(['bash', '-c', f'source "{script}" >/dev/null && printf %s "$JAVA_HOME"'], capture_output=True, text=True).stdout if os.path.exists(script) else os.environ.get('JAVA_HOME', '')
    path = f'{home}/bin/java' if home else shutil.which('java')
    if not path or not os.path.exists(path): fail('brak Javy 25+ (JAVA_HOME)')
    return path
def catalog():
    path = f'{WORK}/src/geofabrik.json'
    if not os.path.exists(path) or time.time() - os.path.getmtime(path) > 7 * 86400:
        if os.path.exists(path): os.remove(path)
        fetch('https://download.geofabrik.de/index-v1-nogeom.json', path)
    return {f['properties']['id']: f['properties'] for f in load(path)['features']}
def country(name):
    """Kod ISO albo nazwa z Geofabrik → (kod, ustawienia)."""
    if name.upper() in COUNTRIES: return name.upper(), COUNTRIES[name.upper()]
    for code, c in COUNTRIES.items():
        if c['source'] == name: return code, c
    for key, p in catalog().items():
        codes = p.get('iso3166-1:alpha2') or []
        if len(codes) == 1 and (key == name or codes[0] == name.upper()): return codes[0], dict(source=key)
    fail(f'nie znam kraju „{name}”; użyj nazwy z https://download.geofabrik.de albo dopisz go do COUNTRIES')
def source(name):
    """Pobiera plik kraju i sprawdza sumę MD5 z Geofabrik."""
    path = f'{WORK}/src/{name}.osm.pbf'
    if os.path.exists(path): return path
    # Geofabrik ma kilka serwerów. Gdy publikuje nowe pliki (ok. północy UTC), część odpowiada 404 albo wcale, więc pytamy do skutku.
    def ask(*args):
        for i in range(12):
            r = subprocess.run(['curl', '-fsSL', '--connect-timeout', '20', '--max-time', '60', *args], stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.strip(): return r.stdout
            log('serwer nie odpowiada, próba', i + 1, r.stderr.strip()); time.sleep(min(60, 10 + 10 * i))
        fail('brak odpowiedzi: ' + args[-1])
    for turn in range(3):
        for f in (path + '.new.part', path + '.new'):
            if os.path.exists(f): os.remove(f)      # resztka może być z innego wydania
        try:
            url, size = ask('-I', '-o', '/dev/null', '-w', '%{url_effective} %header{content-length}', catalog()[name]['urls']['pbf']).split()[:2]; log('pobieram', url, f'{int(size) / 1e6:.0f} MB')
            want = ask(url + '.md5').split()[0]; fetch(url, path + '.new', int(size))
        except SystemExit as e: log(e, '– pytam o adres od nowa'); continue      # plik z tą datą mógł właśnie zniknąć
        if digest(path + '.new', 'md5') == want: break
        log('zła suma MD5, od nowa')
    else: fail('nie udało się pobrać źródła ' + name)
    os.replace(path + '.new', path); return path
def data_date(pbf):
    r = osmium.io.Reader(pbf, osmium.osm.NOTHING); d = r.header().get('osmosis_replication_timestamp'); r.close()
    return d[:10] if d else datetime.date.fromtimestamp(os.path.getmtime(pbf)).isoformat()

# ---------------------------------------------------------------- granice
class Plane:
    """Płaszczyzna w kilometrach: wystarcza do upraszczania i zapasów, a kafelki zostają w niej prostokątami."""
    def __init__(self, lat): self.x = 111.32 * math.cos(math.radians(lat)); self.y = 110.95
    def back(self, g): return shapely.transform(g, lambda a: a / [self.x, self.y])
class Border:
    def __init__(self, relation, tags): self.relation = relation; self.tags = tags; self.level = int(tags.get('admin_level') or 0); self.ways = []; self.lost = 0; self.lines = []; self.shape = None; self.parent = None; self.id = None; self.outline = None
def borders(pbf, extra=()):
    """Granice administracyjne do poziomu 6 i relacje [extra]. lost = ilu odcinków brakuje w pliku: u sąsiadów wielu, ale czasem jednego także we własnym kraju (Geofabrik przycina pliki)."""
    found = []; FP = osmium.FileProcessor; E = osmium.osm; ID = osmium.filter.IdFilter
    for o in FP(pbf, E.RELATION).with_filter(osmium.filter.KeyFilter('boundary')):
        g = dict((t.k, t.v) for t in o.tags)
        if o.id in extra or g.get('boundary') == 'administrative' and g.get('admin_level') in ('2', '3', '4', '5', '6') and g.get('type') in ('boundary', 'multipolygon'):
            b = Border(o.id, g); b.ways = [m.ref for m in o.members if m.type == 'w' and m.role in ('outer', 'inner', '')]; found.append(b)
    ways = {}; nodes = {}
    for o in FP(pbf, E.WAY).with_filter(ID({w for b in found for w in b.ways})): ways[o.id] = [n.ref for n in o.nodes]
    for o in FP(pbf, E.NODE).with_filter(ID({n for w in ways.values() for n in w})): nodes[o.id] = (o.location.lon, o.location.lat)
    for b in found: good = [w for w in b.ways if w in ways and all(n in nodes for n in ways[w])]; b.lost = len(b.ways) - len(good); b.ways = good
    found = [b for b in found if b.ways]
    if not found: fail('w pliku nie ma granic')
    return found, ways, nodes
def shore(parts, left):
    """Morze terytorialne (i inne resztki poza podziałem) dostaje najbliższy region: mapa nie urywa się na plaży, a kafelki z samą wodą prawie nic nie ważą."""
    spots = []; owner = []
    for b in parts:
        p = shapely.points(np.unique(shapely.get_coordinates(b.shape.boundary.simplify(0.5).segmentize(3)), axis=0)); p = p[shapely.dwithin(p, left, 1)]; spots += list(p); owner += [b] * len(p)
    cells = shapely.get_parts(shapely.voronoi_polygons(shapely.multipoints(spots), extend_to=left)); own = {}
    for i, c in zip(*shapely.STRtree(cells).query(np.array(spots), predicate='intersects')): own.setdefault(int(c), owner[i])
    for b in parts:
        mine = [cells[c] for c, o in own.items() if o is b]
        if mine: b.shape = shapely.union_all([b.shape, unary_union(mine).intersection(left)], grid_size=1e-5)
def outlines(parts):
    """Obrysy uproszczone wspólnie, więc sąsiednie regiony mają tę samą linię: bez szpar i zakładek."""
    net = shapely.union_all([b.shape.boundary for b in parts], grid_size=1e-5)
    if net.geom_type != 'LineString': net = linemerge(net)      # kraj z jednej zamkniętej linii: nie ma czego łączyć
    if net.geom_type != 'MultiLineString': net = MultiLineString([net])
    faces = list(polygonize(unary_union(net.simplify(OUTLINE_KM, preserve_topology=True)))); own = {b: [] for b in parts}
    for b in parts: shapely.prepare(b.shape)
    for f in faces:
        spot = f.representative_point()
        for b in parts:
            if b.shape.contains(spot): own[b].append(f); break
    for b in parts:
        g = unary_union(own[b]); polys = sorted(g.geoms if hasattr(g, 'geoms') else [g], key=lambda p: -p.area)
        b.outline = MultiPolygon([Polygon(p.exterior, [h for h in p.interiors if Polygon(h).area >= SMALL_KM2]) for i, p in enumerate(polys) if i == 0 or p.area >= SMALL_KM2])
def divide(pbf, code, conf, megabytes):
    """Części kraju jako [Border] (same pliki) i grupy (kraj, ewentualnie część dzielona dalej)."""
    found, ways, nodes = borders(pbf, {i for d in conf.get('deeper', {}).values() if isinstance(d, list) for i in d})
    top = next((b for b in found if b.level == 2 and code in (b.tags.get('ISO3166-1'), b.tags.get('ISO3166-1:alpha2'))), None) or fail(f'brak granicy państwa {code} w pliku źródłowym')
    lats = [nodes[n][1] for w in top.ways for n in ways[w]]; plane = Plane((min(lats) + max(lats)) / 2)
    title = lambda b: f'{b.tags.get("name:en") or b.tags.get("name")} (relacja {b.relation})'
    def shape(b):
        """Obszar granicy; pusty, gdy nie da się jej domknąć. Krótkie luki zamyka prosta linia – ta sama dla kraju i jego regionu, bo brakuje im tego samego odcinka."""
        if b.shape is not None: return b.shape
        b.lines = [LineString([(nodes[n][0] * plane.x, nodes[n][1] * plane.y) for n in ways[w]]) for w in dict.fromkeys(b.ways) if len(ways[w]) > 1]; b.shape = Polygon()
        if b.lost:
            ends = {}
            for l in b.lines:
                for p in (l.coords[0], l.coords[-1]): ends[p] = ends.get(p, 0) + 1
            loose = [p for p, n in ends.items() if n % 2]; gap = 0
            while loose: p = loose.pop(); q = min(loose, key=lambda q: math.dist(p, q)); loose.remove(q); b.lines.append(LineString([p, q])); gap += math.dist(p, q)
            if gap > min(GAP_KM, 0.05 * sum(l.length for l in b.lines)): return b.shape
            log(f'uwaga: w pliku brakuje {b.lost} odcinków granicy {title(b)}; domykam {gap:.1f} km prostą linią')
        b.shape = shapely.build_area(shapely.GeometryCollection(b.lines)); return b.shape
    if shape(top).is_empty:
        # zapas: kraj jako suma swoich części (bez morza)
        parts = [shape(b) for b in found if b.level == (conf.get('level') or 4) and b.tags.get('ISO3166-2', '').startswith(code + '-')]
        if not parts or any(p.is_empty for p in parts): fail(f'granicy państwa {title(top)} nie da się złożyć: brakuje {top.lost} odcinków')
        log(f'uwaga: granica państwa {title(top)} jest niepełna; biorę sumę {len(parts)} części'); top.shape = unary_union(parts)
    shapely.prepare(top.shape)
    def inside(area, level):
        out = []
        for b in found:
            if b.relation not in level if isinstance(level, list) else b.level != level: continue
            iso = b.tags.get('ISO3166-2', '')
            if iso and not iso.startswith(code + '-'): continue
            s = shape(b)
            if not s.is_empty:
                if area.shape.contains(s.representative_point()): out.append(b)
                elif iso and area is top: log('uwaga: pomijam część leżącą poza granicą państwa:', title(b))
                continue
            # niepełna granica: sąsiad ma tu tylko brzeg, ale własny region nie może zniknąć po cichu
            own = shapely.points([nodes[n] for w in b.ways for n in ways[w]]) if not iso else None
            if iso or shapely.contains(area.shape, shapely.transform(own, lambda a: a * [plane.x, plane.y])).mean() > 0.5: fail(f'niepełna granica części kraju: {title(b)}, brakuje {b.lost} odcinków')
        return out
    top.id = code.lower(); groups = [top]; level = conf.get('level')
    if not level and megabytes > conf.get('whole', WHOLE_MB):
        for k in (4, 3, 5, 6):
            found_k = inside(top, k)
            if len(found_k) > 1 and unary_union([b.shape for b in found_k]).area > 0.9 * top.shape.area: level = k; break
        else: log('uwaga: brak podziału pokrywającego kraj, zostaje jeden plik')
    parts = [top]
    if level:
        parts = []
        for b in inside(top, level):
            b.parent = top; deeper = conf.get('deeper', {}).get(b.tags.get('ISO3166-2'))
            if deeper:
                groups.append(b); small = inside(b, deeper)
                for s in small: s.parent = b
                parts += small
            else: parts.append(b)
        if len(parts) < 2: fail(f'podział na poziomie {level} nic nie dał')
        if len(parts) != conf.get('parts', len(parts)): fail(f'{code}: części jest {len(parts)}, a powinno być {conf["parts"]}: ' + ', '.join(title(b) for b in parts))
    else: groups = []
    for b in parts: b.land = b.shape.area
    left = top.shape.difference(unary_union([b.shape for b in parts])); log(f'{len(parts)} części; {left.area:.0f} z {top.shape.area:.0f} km² poza podziałem (zwykle morze) dostają najbliższe')
    if left.area > 1: shore(parts, left)
    outlines(parts); return parts, groups, plane
def naming(b, conf, known):
    t = b.tags; local = t.get('name', ''); latin = bool(re.match(r'^[^\u0370-\uffff]*$', local)); en = t.get('name:en') or local; pl = conf.get('names', {}).get(b.relation) or t.get('name:pl') or (local if latin else en)
    cut = lambda s, k: re.sub(conf.get(k, r'^$'), '', s) or s; pl = cut(pl, 'trim'); pl = pl[:1].upper() + pl[1:]
    if b.id is None and b.relation in known: b.id = known[b.relation]
    if b.id is None:
        s = cut(cut(t.get(conf.get('slug', 'name')) or (local if latin else en), 'trim'), 'trim_id').translate(str.maketrans({'ł': 'l', 'Ł': 'L', 'ß': 'ss', 'đ': 'd', 'Đ': 'D', 'ø': 'o', 'æ': 'ae', '/': '-'}))
        s = re.sub(r'[^a-z0-9]+', '-', unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode().lower()).strip('-'); b.id = f'{conf["code"].lower()}-{s}'
    return {'pl': pl, 'en': en}

def encode(ring):
    """Encoded polyline (Google), 3 miejsca po przecinku, kolejność szer., dł."""
    out = []; last = (0, 0)
    for lon, lat in ring:
        now = (round(lat * 1e3), round(lon * 1e3))
        if now == last and out: continue
        for v, w in zip(now, last):
            d = (v - w) << 1; d = ~d if v < w else d
            while d >= 32: out.append(chr((d & 31 | 32) + 63)); d >>= 5
            out.append(chr(d + 63))
        last = now
    return ''.join(out)
def decode(text):
    out = []; now = [0, 0]; i = 0; axis = 0
    while i < len(text):
        v = s = 0
        while True:
            c = ord(text[i]) - 63; i += 1; v |= (c & 31) << s; s += 5
            if c < 32: break
        now[axis] += ~(v >> 1) if v & 1 else v >> 1; axis ^= 1
        if axis == 0: out.append((now[1] / 1e3, now[0] / 1e3))
    return out

# ---------------------------------------------------------------- PMTiles
class Archive:
    """Nagłówek i spis kafelków PMTiles v3."""
    def __init__(self, path):
        self.path = path
        with open(path, 'rb') as f:
            head = f.read(127)
            if head[:8] != b'PMTiles\x03': fail('to nie jest PMTiles 3: ' + path)
            self.f = struct.unpack('<11Q', head[8:96]); self.clustered, self.inner, self.packing, self.kind, self.low, self.high = head[96:102]
            self.box = [v / 1e7 for v in struct.unpack('<4i', head[102:118])]; rows = [[], [], [], []]
            def read(at, n):
                f.seek(at); b = gzip.decompress(f.read(n)); i = 0
                def nums(k):
                    nonlocal i; out = []
                    for _ in range(k):
                        v = b[i]; i += 1
                        if v > 127:
                            v &= 127; s = 7
                            while True:
                                c = b[i]; i += 1; v |= (c & 127) << s; s += 7
                                if c < 128: break
                        out.append(v)
                    return out
                count = nums(1)[0]; ids = np.cumsum(np.array(nums(count), dtype=np.int64)).tolist(); runs = nums(count); sizes = nums(count); raw = nums(count); last = 0
                for k in range(count):
                    at = raw[k] - 1 if raw[k] else last; last = at + sizes[k]
                    if runs[k] == 0: read(self.f[4] + at, sizes[k])
                    else:
                        for r, v in zip(rows, (ids[k], runs[k], self.f[6] + at, sizes[k])): r.append(v)
            read(self.f[0], self.f[1])
        ids, self.runs, self.offsets, self.sizes = (np.array(r, dtype=np.int64) for r in rows); self.starts = ids
        self.ids = np.repeat(ids, self.runs) + (np.arange(self.runs.sum()) - np.repeat(np.cumsum(self.runs) - self.runs, self.runs)) if len(ids) else ids
        self.contents = len(np.unique(self.offsets))
    def whole(self): return self.f[6] + self.f[7] == os.path.getsize(self.path)
    def tile(self, f, i):
        k = int(np.searchsorted(self.starts, i, 'right')) - 1; f.seek(int(self.offsets[k])); return f.read(int(self.sizes[k]))
BASE = [(4 ** z - 1) // 3 for z in range(MAX_ZOOM + 2)]
def places(ids, z):
    """Numery kafelków przybliżenia z → kolumny i wiersze (odwrotna krzywa Hilberta)."""
    t = ids - BASE[z]; x = np.zeros_like(t); y = np.zeros_like(t); s = 1
    while s < 1 << z:
        rx = 1 & (t >> 1); ry = 1 & (t ^ rx); flip = (ry == 0) & (rx == 1); x = np.where(flip, s - 1 - x, x); y = np.where(flip, s - 1 - y, y)
        x, y = np.where(ry == 0, y, x) + s * rx, np.where(ry == 0, x, y) + s * ry; t = t >> 2; s <<= 1
    return x, y
def boxes(ids, plane):
    """Prostokąty kafelków na płaszczyźnie, w kolejności ids (posortowanych)."""
    out = []
    for z in range(MIN_ZOOM, MAX_ZOOM + 1):
        part = ids[(ids >= BASE[z]) & (ids < BASE[z + 1])]; x, y = places(part, z); n = 1 << z
        lat = lambda r: np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * r / n)))); lon = lambda c: c / n * 360 - 180
        out.append(shapely.box(lon(x) * plane.x, lat(y + 1) * plane.y, lon(x + 1) * plane.x, lat(y) * plane.y))
    return np.concatenate(out)

# ---------------------------------------------------------------- budowa
def poly(path, shape):
    """Plik .poly dla Planetilera (budowa kawałkami)."""
    with open(path, 'w') as f:
        f.write('regiony\n'); n = 0
        for p in shape.geoms if hasattr(shape, 'geoms') else [shape]:
            for hole, ring in [(False, p.exterior)] + [(True, r) for r in p.interiors]:
                n += 1; f.write(('!' if hole else '') + f'{n}\n' + ''.join(f'  {x:.6f} {y:.6f}\n' for x, y in ring.coords) + 'END\n')
        f.write('END\n')
def build(name, release, previous=None, passes=None, keep=False, level=None, tiles_from=None):
    code, conf = country(name); conf = {**conf, 'code': code}; box = f'{WORK}/build/{code.lower()}'; shutil.rmtree(box, ignore_errors=True); os.makedirs(box)
    if level: conf['level'] = level; conf.pop('parts', None)
    if TIGHT and keep: fail('TIGHT=1 kasuje źródło, nie łącz z --keep')
    folder = f'{OUT}/{release}'; os.makedirs(folder, exist_ok=True); logs = f'{WORK}/log'; os.makedirs(logs, exist_ok=True); logfile = f'{logs}/{code.lower()}.log'; open(logfile, 'w').close()
    planetiler = tool('planetiler.jar'); pm = tool('pmtiles'); jvm = java(); times = {}; t0 = time.time()
    pbf = source(conf['source']); megabytes = os.path.getsize(pbf) / 1e6; date = data_date(pbf); times['source'] = time.time() - t0; t0 = time.time()
    parts, groups, plane = divide(pbf, code, conf, megabytes); known = {r['relation']: r['id'] for r in (previous or {}).get('regions', []) if r['country'] == code}
    names = {b: naming(b, conf, known) for b in groups + [p for p in parts if p not in groups]}; ids = [b.id for b in names]
    if len(set(ids)) != len(ids): fail(f'powtórzone id: {sorted(i for i in set(ids) if ids.count(i) > 1)}')
    times['borders'] = time.time() - t0
    log(code, f'{megabytes:.0f} MB, dane z {date}, regiony:', ', '.join(p.id for p in parts))
    for p in parts:
        # do cięcia prawdziwa granica i obrys, z zapasem: każde miejsce w obrysie ma w pliku swój kafelek
        p.true = p.shape.simplify(0.05); p.cut = unary_union([p.true.buffer(0), p.outline.buffer(0)]).buffer(EDGE_KM, quad_segs=2).simplify(0.1)
        save(f'{box}/{p.id}.geojson', {'type': 'Feature', 'properties': {}, 'geometry': mapping(plane.back(p.cut))})
    meter = Meter([box, pbf, f'{WORK}/sources', f'{WORK}/bin', *(f'{folder}/{p.id}.pmtiles' for p in parts)]); entries = {}; stats = []; build_time = cut_time = 0
    # kraj w kilku podejściach, gdy brakuje dysku: zawsze z całego pliku źródłowego, więc żaden kafelek nie jest ucięty
    passes = 1 if tiles_from else min(passes or (conf.get('passes', 1) if TIGHT else 1), len(parts)); queue = sorted(parts, key=lambda p: p.cut.centroid.x); total = sum(p.cut.area for p in queue); turns = [[] for _ in range(passes)]; seen = 0
    for p in queue: turns[min(passes - 1, int(seen / total * passes))].append(p); seen += p.cut.area
    turns = [t for t in turns if t]
    for n, turn in enumerate(turns):
        big = f'{box}/_kraj.pmtiles'; t0 = time.time(); log(f'{code}: kafelki, podejście {n + 1} z {len(turns)}')
        extra = ['--compress-temp'] + (['--free-osm-after-read'] if n == len(turns) - 1 else []) if TIGHT else []
        if n == 0: extra += ['--fetch-wikidata', '--wikidata-max-age=P60D']
        if len(turns) > 1: poly(f'{box}/turn.poly', plane.back(unary_union([p.cut for p in turn]))); extra.append(f'--polygon={box}/turn.poly')
        if tiles_from: big = tiles_from
        else: meter.run([jvm, f'-Xmx{HEAP}', '-jar', planetiler, 'openmaptiles', f'--osm-path={pbf}', f'--output={big}', '--force', f'--threads={THREADS}', f'--download-dir={WORK}/sources', f'--tmpdir={box}/tmp', f'--wikidata-cache={WORK}/sources/wikidata_names.json',
            f'--minzoom={MIN_ZOOM}', f'--maxzoom={MAX_ZOOM}', '--languages=pl,en', f'--only-layers={LAYERS}', '--loginterval=60s', *extra], logfile)
        shutil.rmtree(f'{box}/tmp', ignore_errors=True); build_time += time.time() - t0; t0 = time.time(); whole = Archive(big); tiles = boxes(whole.ids, plane)
        for p in turn:
            name_ = f'{p.id}.pmtiles'; path = f'{folder}/{name_}'; part = f'{box}/{name_}'
            meter.run([pm, 'extract', big, part, f'--region={box}/{p.id}.geojson', '--quiet'], logfile); meter.run([pm, 'verify', part], logfile)
            a = Archive(part); shapely.prepare(p.true); need = whole.ids[shapely.intersects(p.true, tiles)]; missing = np.setdiff1d(need, a.ids); size = os.path.getsize(part)
            if len(missing): fail(f'{p.id}: brakuje {len(missing)} z {len(need)} kafelków')
            if not a.whole() or (a.low, a.high) != (MIN_ZOOM, MAX_ZOOM) or a.kind != 1 or a.packing != 2: fail(f'{p.id}: zły nagłówek')
            if size >= MAX_BYTES: fail(f'{p.id}: {size / 1e9:.2f} GB, za duży plik – podziel głębiej (level, deeper)')
            # ile kafelków powinno być przy pełnym pokryciu: pustych kafelków (np. pustynia) Planetiler nie zapisuje
            area = lambda z: p.true.area / ((40075.017 / 2 ** z * math.cos(math.radians(p.true.centroid.y / plane.y))) ** 2)
            deep = int(((a.ids >= BASE[MAX_ZOOM]) & (a.ids < BASE[MAX_ZOOM + 1])).sum()); os.replace(part, path); out = plane.back(p.outline); b = out.bounds
            rings = [r for g in out.geoms for r in [g.exterior, *g.interiors]]
            entries[p.id] = dict(id=p.id, parent=p.parent.id if p.parent else None, country=code, name=names[p], relation=p.relation, osm=date,
                bbox=[math.floor(b[0] * 1e3) / 1e3, math.floor(b[1] * 1e3) / 1e3, math.ceil(b[2] * 1e3) / 1e3, math.ceil(b[3] * 1e3) / 1e3], bytes=size, sha256=digest(path), file=f'{release}/{name_}', outline=[encode(r.coords) for r in rings])
            stats.append(dict(id=p.id, bytes=size, tiles=len(a.ids), z14=deep, fill=round(deep / area(MAX_ZOOM), 3), contents=a.contents, km2=round(p.land), points=sum(len(r.coords) for r in rings)))
            log(f'  {p.id}: {size / 1e6:.1f} MB, {len(a.ids)} kafelków')
        cut_time += time.time() - t0
        if not tiles_from: os.remove(big)
    order = []
    def add(b, group):
        if group:
            kids = [p for p in parts if p.parent is b] + [g for g in groups if g.parent is b]
            row = dict(id=b.id, parent=b.parent.id if b.parent else None, country=code, name=names[b], relation=b.relation, osm=date); order.append(row)
            under = [add(k, k in groups) for k in sorted(kids, key=lambda k: names[k]['pl'])]; row['bbox'] = [f(u['bbox'][i] for u in under) for i, f in enumerate((min, min, max, max))]; row['bytes'] = sum(u['bytes'] for u in under); return row
        order.append(entries[b.id]); return entries[b.id]
    add(groups[0] if groups else parts[0], bool(groups)); times.update(tiles=build_time, cut=cut_time)
    result = dict(country=code, release=release, osm=date, regions=order, stats=stats, build=dict(source_mb=round(megabytes), passes=len(turns), seconds={k: round(v) for k, v in times.items()}, memory_gb=round(meter.memory / 1e9, 2), disk_gb=round(meter.disk / 1e9, 1), free_gb=round(meter.free / 1e9)))
    save(f'{OUT}/countries/{code}.json', result, indent=1); shutil.rmtree(box)
    if not keep and os.path.exists(pbf): os.remove(pbf)
    log(code, 'gotowe:', f'{order[0]["bytes"] / 1e6:.0f} MB', result['build'])

# ---------------------------------------------------------------- spis i sprawdzenie
def index(release, previous=None, fragments=None):
    """Składa spis: nowe wyniki krajów, a dla krajów bez nowych wyników wpisy z poprzedniego spisu."""
    folder = fragments or f'{OUT}/countries'; new = {d['country']: d for d in (load(f'{folder}/{f}') for f in sorted(os.listdir(folder)) if f.endswith('.json'))}; old = {}
    for r in (previous or {}).get('regions', []): old.setdefault(r['country'], []).append(r)
    for code, d in new.items():
        lost = {r['id'] for r in old.get(code, [])} - {r['id'] for r in d['regions']}
        if lost: fail(f'{code}: w nowym spisie brakuje regionów {sorted(lost)}')
    rows = {**old, **{c: d['regions'] for c, d in new.items()}}; regions = [r for c in sorted(rows, key=lambda c: rows[c][0]['name']['pl']) for r in rows[c]]
    data = dict(format=1, version=release, osm=max(r['osm'] for r in regions), attribution=ATTRIBUTION, schema='OpenMapTiles 3.16', minzoom=MIN_ZOOM, maxzoom=MAX_ZOOM, regions=regions)
    save(f'{OUT}/index.json', data, separators=(',', ':')); log(f'index.json: {sum("file" in r for r in regions)} plików, {sum(r["bytes"] for r in regions if "file" in r) / 1e9:.2f} GB, spis {os.path.getsize(f"{OUT}/index.json") // 1024} kB'); return data
def check(previous=None, only=None):
    """Sprawdza pliki ze spisu od zera, niezależnie od budowy."""
    data = load(f'{OUT}/index.json'); pm = tool('pmtiles'); ids = [r['id'] for r in data['regions']]; bad = []; shared = {}; old = {r['id']: r for r in (previous or {}).get('regions', [])}; count = 0
    if len(set(ids)) != len(ids): bad.append('powtórzone id')
    for i, r in enumerate(data['regions']):
        if r['parent'] and r['parent'] not in ids[:i]: bad.append(f'{r["id"]}: rodzic nie występuje wcześniej')
        if 'file' not in r:
            if r['bytes'] != sum(k['bytes'] for k in data['regions'] if k['parent'] == r['id']): bad.append(f'{r["id"]}: zła suma wielkości')
            continue
        if only and r['country'] not in only: continue
        path = f'{OUT}/{r["file"]}'; say = lambda t: bad.append(f'{r["id"]}: {t}')
        if not os.path.exists(path): say('brak pliku'); continue
        if os.path.getsize(path) != r['bytes'] or r['bytes'] >= MAX_BYTES: say('zła wielkość')
        if digest(path) != r['sha256']: say('zła suma')
        if subprocess.run([pm, 'verify', path], capture_output=True).returncode: say('pmtiles verify')
        a = Archive(path); count += 1
        if not a.whole() or (a.low, a.high) != (MIN_ZOOM, MAX_ZOOM): say('zły nagłówek')
        # każdy kafelek z6–14, który leży w całości w obrysie, musi być w pliku; puste miejsca (pustynia) dopuszczalne tylko na z13–14
        plane = Plane((r['bbox'][1] + r['bbox'][3]) / 2); area = shapely.MultiPolygon(); net = [LineString([(x * plane.x, y * plane.y) for x, y in decode(t)]) for t in r['outline']]; area = shapely.build_area(unary_union(net)); shapely.prepare(area); holes = {}
        for z in range(MIN_ZOOM, MAX_ZOOM + 1):
            n = 1 << z; col = lambda l: int((l + 180) / 360 * n); row = lambda l: int((1 - math.asinh(math.tan(math.radians(l))) / math.pi) / 2 * n)
            xs, ys = np.meshgrid(np.arange(col(r['bbox'][0]), col(r['bbox'][2]) + 1), np.arange(row(r['bbox'][3]), row(r['bbox'][1]) + 1)); xs = xs.ravel(); ys = ys.ravel()
            lat = lambda q: np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * q / n)))); lon = lambda q: q / n * 360 - 180
            hit = shapely.intersects(area, shapely.box(lon(xs) * plane.x, lat(ys + 1) * plane.y, lon(xs + 1) * plane.x, lat(ys) * plane.y)); part = a.ids[(a.ids >= BASE[z]) & (a.ids < BASE[z + 1])]; x, y = places(part, z)
            missing = int((~np.isin(xs[hit] * n + ys[hit], x * n + y)).sum())
            if missing: holes[z] = (missing, int(hit.sum()))
        if holes: log(f'  {r["id"]}: puste kafelki w obrysie (przybliżenie: brak/wszystkie)', holes)
        if any(m > (0.02 if z < 13 else 0.5) * t for z, (m, t) in holes.items()): say(f'za mało kafelków {holes}')
        if r['id'] in old and r['bytes'] < 0.8 * old[r['id']]['bytes']: say(f'plik mniejszy niż 80% poprzedniego ({r["bytes"]} < {old[r["id"]]["bytes"]})')
        shared.setdefault(r['country'], []).append(a)
    lost = {i for i, r in old.items() if 'file' in r} - set(ids)
    if lost: bad.append(f'zniknęły regiony {sorted(lost)}')
    for code, files in shared.items():
        # kafelek na styku regionów musi być w obu plikach identyczny
        seen, times = np.unique(np.concatenate([a.ids for a in files]), return_counts=True); both = seen[times > 1]; pick = random.Random(1).sample(both.tolist(), min(2000, len(both))); wrong = 0; handles = [open(a.path, 'rb') for a in files]
        for i in pick: wrong += len({a.tile(h, i) for a, h in zip(files, handles) if a.ids[min(np.searchsorted(a.ids, i), len(a.ids) - 1)] == i}) != 1
        for h in handles: h.close()
        if len(files) > 1: log(f'  {code}: {len(both)} wspólnych kafelków na stykach, porównano {len(pick)}, różnych {wrong}')
        # budowa kilkoma podejściami: na małych przybliżeniach brakuje czasem etykiet miast spoza budowanej części, sam region jest kompletny
        path = f'{OUT}/countries/{code}.json'; passes = load(path)['build']['passes'] if os.path.exists(path) else 1
        if wrong > (0.02 * len(pick) if passes > 1 else 0): bad.append(f'{code}: różne kafelki na stykach')
    for b in bad: print('BŁĄD', b)
    log('sprawdzono', count, 'plików,', 'błędów:' if bad else 'wszystko w porządku', len(bad) or ''); return not bad

def gh(*args): return subprocess.run(['gh', *args], check=True, capture_output=True, text=True).stdout
def releases(data): return {r['file'].split('/')[0] for r in data['regions'] if 'file' in r} | {data['version']}
def remote():
    """Czy każdy plik ze spisu jest już w swoim wydaniu na GitHubie: wielkość i suma. Dopiero potem wolno opublikować spis."""
    data = load(f'{OUT}/index.json'); bad = []; assets = {t: {a['name']: a for a in json.loads(gh('release', 'view', t, '--json', 'assets'))['assets']} for t in releases(data)}
    for r in data['regions']:
        if 'file' not in r: continue
        tag, name = r['file'].split('/'); a = assets[tag].get(name)
        if not a or a['size'] != r['bytes'] or a.get('state', 'uploaded') != 'uploaded' or (a.get('digest') or 'sha256:' + r['sha256']) != 'sha256:' + r['sha256']: bad.append(r['file'])
    if bad: fail('w wydaniach brakuje plików albo są inne: ' + ', '.join(bad))
    log('wydania mają wszystkie pliki ze spisu')
def prune(previous):
    """Zostają wydania z nowego i z poprzedniego spisu (trwające pobierania); starsze znikają."""
    keep = releases(load(f'{OUT}/index.json')) | (releases(previous) if previous else set())
    for r in json.loads(gh('release', 'list', '--limit', '200', '--json', 'tagName,isDraft')):
        if re.fullmatch(r'\d{4}-\d\d-\d\d[a-z]?', r['tagName']) and not r['isDraft'] and r['tagName'] not in keep: gh('release', 'delete', r['tagName'], '--yes', '--cleanup-tag'); log('skasowane wydanie', r['tagName'])

if __name__ == '__main__':
    p = argparse.ArgumentParser(description='Mapy offline regionów'); p.add_argument('command', choices=['build', 'index', 'check', 'list', 'remote', 'prune']); p.add_argument('countries', nargs='*')
    p.add_argument('--release', default=datetime.date.today().isoformat()); p.add_argument('--previous'); p.add_argument('--fragments'); p.add_argument('--passes', type=int); p.add_argument('--level', type=int)
    p.add_argument('--keep', action='store_true', help='nie kasuj pliku źródłowego'); p.add_argument('--tiles', help='gotowe kafelki całego kraju: tylko potnij'); p.add_argument('--json', action='store_true'); a = p.parse_intermixed_args()
    previous = load(a.previous) if a.previous and os.path.exists(a.previous) else None
    if a.command == 'list':
        unknown = [x for x in a.countries if x.upper() not in COUNTRIES]
        if unknown: fail('nie ma w COUNTRIES: ' + ' '.join(unknown))
        rows = [dict(country=c, source=v['source'], passes=v.get('passes', 1)) for c, v in COUNTRIES.items() if not a.countries or c in [x.upper() for x in a.countries]]
        print(json.dumps(rows) if a.json else '\n'.join(f'{r["country"]}  {r["source"]}' for r in rows))
    elif a.command == 'build':
        if not a.countries: fail('podaj kraj, np. build pl sk')
        for c in a.countries: build(c, a.release, previous, a.passes, a.keep, a.level, os.path.abspath(a.tiles) if a.tiles else None); index(a.release, previous)
    elif a.command == 'remote': remote()
    elif a.command == 'prune': prune(previous)
    elif a.command == 'index': index(a.release, previous, a.fragments)
    elif not check(previous, [country(c)[0] for c in a.countries] or None): sys.exit(1)
