# -*- coding: utf-8 -*-
"""
Hava Kâhini — çok kaynaklı, kendi isabetini ölçen hava tahmini (v1)
- Uygulama: http://localhost:8792/
- 12+ bağımsız kaynaktan (ECMWF, ICON, UKMO, GFS, ARPEGE, JMA, GEM, KNMI, DMI, MET Norway, wttr.in, 7Timer!
  + isteğe bağlı OpenWeatherMap / WeatherAPI) saatlik tahmin çeker.
- Her saat gerçek gözlemle (en yakın havalimanı METAR'ı + Open-Meteo anlık) karşılaştırır, her kaynağa
  isabet puanı verir ve birleşik tahminde en az yanılan kaynağa en çok ağırlığı verir.
- Veriler data/hava.db (SQLite) içinde; ayarlar config.json.
Sadece Python standart kütüphanesi gerekir.
"""
import json, os, sys, re, math, time, threading, logging, sqlite3, gzip, webbrowser
import urllib.request, urllib.parse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

APP_VERSION = '1'
BASE = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)
DATA_DIR = os.path.join(BASE, 'data')
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_FILE = os.path.join(BASE, 'config.json')
DB_FILE = os.path.join(DATA_DIR, 'hava.db')
LATEST_FILE = os.path.join(DATA_DIR, 'latest.json')
LOG_FILE = os.path.join(DATA_DIR, 'server.log')
APP_HTML = os.path.join(BASE, 'app.html')

DEFAULT_CONFIG = {
    "port": 8792,
    "host": "127.0.0.1",                 # telefondan da açmak için "0.0.0.0"
    "location": {"name": "", "lat": None, "lon": None},   # boşsa IP'den bulunur; arayüzden değiştirilebilir
    "fetch_minutes": 30,                 # tahmin kaynaklarını yenileme aralığı
    "obs_minutes": 20,                   # gerçek gözlem (METAR) yenileme aralığı
    "open_browser_on_start": False,
    "metar_station": "",                 # boş = en yakın havalimanı otomatik (İstanbul: LTBA/LTFM)
    "metno_user_agent": "HavaKahini/1.0 (kisisel masaustu uygulamasi)",  # MET Norway kimlik ister; istersen e-postanı ekle
    "openweathermap_key": "",            # isteğe bağlı: openweathermap.org ücretsiz anahtar
    "weatherapi_key": "",                # isteğe bağlı: weatherapi.com ücretsiz anahtar
    "sources_disabled": [],              # örn. ["7timer", "wttr"]
    "stats_days": 14,                    # isabet puanı bu kadar günlük geçmişe bakar
    "keep_days": 45,                     # veritabanında tutulacak geçmiş
}

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[logging.FileHandler(LOG_FILE, encoding='utf-8'), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger('hava')
for _st in (sys.stdout, sys.stderr):
    try: _st.reconfigure(encoding='utf-8', errors='replace')
    except Exception: pass

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) HavaKahini/1.0'

# --------------------------------------------------------------------------- kaynaklar
# prior: kaynağın başlangıç isabet puanı (literatürdeki model başarısına göre); ölçüm biriktikçe önemini yitirir
SOURCES = {
    'ecmwf':      dict(name='ECMWF IFS',        org='Avrupa Orta Vadeli Tahmin Merkezi', prior=72, kind='openmeteo', model='ecmwf_ifs025'),
    'icon':       dict(name='ICON',             org='DWD · Alman Meteoroloji',           prior=70, kind='openmeteo', model='icon_seamless'),
    'ukmo':       dict(name='UKMO',             org='İngiliz Met Office',                prior=68, kind='openmeteo', model='ukmo_seamless'),
    'gfs':        dict(name='GFS',              org='NOAA · ABD',                        prior=64, kind='openmeteo', model='gfs_seamless'),
    'arpege':     dict(name='ARPEGE/AROME',     org='Météo-France',                      prior=66, kind='openmeteo', model='meteofrance_seamless'),
    'knmi':       dict(name='KNMI Harmonie',    org='Hollanda Meteoroloji',              prior=65, kind='openmeteo', model='knmi_seamless'),
    'dmi':        dict(name='DMI Harmonie',     org='Danimarka Meteoroloji',             prior=65, kind='openmeteo', model='dmi_seamless'),
    'jma':        dict(name='JMA',              org='Japonya Meteoroloji',               prior=62, kind='openmeteo', model='jma_seamless'),
    'gem':        dict(name='GEM',              org='Kanada Çevre Bakanlığı',            prior=62, kind='openmeteo', model='gem_seamless'),
    'metno':      dict(name='MET Norway (Yr)',  org='Norveç Meteoroloji',                prior=70, kind='metno'),
    'wttr':       dict(name='wttr.in',          org='World Weather Online',              prior=58, kind='wttr'),
    '7timer':     dict(name='7Timer!',          org='Çin Bilimler Akademisi (GFS)',      prior=50, kind='7timer'),
    'owm':        dict(name='OpenWeatherMap',   org='OpenWeather Ltd',                   prior=62, kind='owm', key='openweathermap_key'),
    'weatherapi': dict(name='WeatherAPI',       org='WeatherAPI.com',                    prior=60, kind='weatherapi', key='weatherapi_key'),
}
CATS = ['clear', 'pcloudy', 'cloudy', 'fog', 'rain', 'snow', 'thunder']
WET = {'rain', 'snow', 'thunder'}
BUCKETS = ['0-3 sa', '4-6 sa', '7-12 sa', '13-24 sa', '1-2 gün', '3-7 gün']
PRIOR_K = 30   # bu kadar ölçümden sonra ölçülen isabet, başlangıç puanı kadar söz sahibi olur

def bucket_of(lead):
    if lead <= 3: return 0
    if lead <= 6: return 1
    if lead <= 12: return 2
    if lead <= 24: return 3
    if lead <= 48: return 4
    return 5

def cat3(c):
    if c in WET: return 'yagis'
    if c in ('cloudy', 'fog'): return 'kapali'
    return 'acik'

# --------------------------------------------------------------------------- yardımcılar
CONFIG = {}
def load_config():
    global CONFIG
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding='utf-8') as f:
                cfg.update(json.load(f))
        except Exception as e:
            log.warning('config okunamadı: %s', e)
    CONFIG = cfg
    save_config()
    return cfg

def save_config():
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(CONFIG, f, ensure_ascii=False, indent=2)

def http_get(url, headers=None, timeout=25):
    h = {'User-Agent': UA, 'Accept': 'application/json, */*'}
    if headers: h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        if r.headers.get('Content-Encoding') == 'gzip':
            data = gzip.decompress(data)
        return data.decode('utf-8', 'replace')

def get_json(url, **kw):
    return json.loads(http_get(url, **kw))

OFFSET = [None]   # konumun UTC farkı (saniye); Open-Meteo'dan öğrenilir
def utc_offset():
    if OFFSET[0] is not None: return OFFSET[0]
    return int(-time.timezone if not time.localtime().tm_isdst else -time.altzone)
def now_utc(): return datetime.now(timezone.utc).replace(tzinfo=None)
def to_local(dt_utc): return dt_utc + timedelta(seconds=utc_offset())
def now_local(): return to_local(now_utc())
def hk(dt): return dt.strftime('%Y-%m-%dT%H:00')
def parse_hk(s): return datetime.strptime(s[:13], '%Y-%m-%dT%H')
def hours_between(a, b): return int(round((parse_hk(b) - parse_hk(a)).total_seconds() / 3600))

def fnum(v, default=None):
    try:
        if v is None: return default
        return float(v)
    except Exception:
        return default

def point(temp, precip=0.0, pop=None, cat='cloudy', wind=None, rh=None, cloud=None):
    return {'temp': fnum(temp), 'precip': fnum(precip, 0.0) or 0.0, 'pop': fnum(pop), 'cat': cat,
            'wind': fnum(wind), 'rh': fnum(rh), 'cloud': fnum(cloud)}

def det_prob(mm, cat=None):
    """Sadece miktar veren deterministik modelden saatlik yağış olasılığı türetir."""
    mm = mm or 0
    p = 0.85 if mm >= 1 else 0.7 if mm >= 0.3 else 0.45 if mm >= 0.05 else 0.06
    if cat in WET: p = max(p, 0.5)
    return p

def prob(p):
    """Kaynağın o saat için yağış olasılığı (0-1)."""
    d = det_prob(p.get('precip'), p.get('cat'))
    if p.get('pop') is not None:
        return 0.6 * p['pop'] / 100.0 + 0.4 * d
    return d

# --------------------------------------------------------------------------- kategori eşlemeleri
def wmo_cat(code):
    c = int(code) if code is not None else 3
    if c in (0, 1): return 'clear'
    if c == 2: return 'pcloudy'
    if c == 3: return 'cloudy'
    if c in (45, 48): return 'fog'
    if 51 <= c <= 67 or 80 <= c <= 82: return 'rain'
    if 71 <= c <= 77 or c in (85, 86): return 'snow'
    if c >= 95: return 'thunder'
    return 'cloudy'

def metno_cat(sym):
    s = (sym or '').lower()
    if 'thunder' in s: return 'thunder'
    if 'snow' in s or 'sleet' in s: return 'snow'
    if 'rain' in s: return 'rain'
    if 'fog' in s: return 'fog'
    if s.startswith('clearsky') or s.startswith('fair'): return 'clear'
    if s.startswith('partlycloudy'): return 'pcloudy'
    return 'cloudy'

WWO_FOG = {143, 248, 260}
WWO_THUNDER = {200, 386, 389, 392, 395}
WWO_SNOW = {179, 182, 185, 227, 230, 281, 284, 311, 314, 317, 320, 323, 326, 329, 332, 335, 338, 350, 362, 365, 368, 371, 374, 377}
WWO_RAIN = {176, 263, 266, 293, 296, 299, 302, 305, 308, 353, 356, 359}
def wwo_cat(code):
    c = int(code) if code is not None else 119
    if c in WWO_THUNDER: return 'thunder'
    if c in WWO_SNOW: return 'snow'
    if c in WWO_RAIN: return 'rain'
    if c in WWO_FOG: return 'fog'
    if c == 113: return 'clear'
    if c == 116: return 'pcloudy'
    return 'cloudy'

def text_cat(txt):
    s = (txt or '').lower()
    if 'thunder' in s or 'fırtına' in s: return 'thunder'
    if 'snow' in s or 'sleet' in s or 'blizzard' in s or 'ice' in s or 'kar' in s: return 'snow'
    if 'rain' in s or 'drizzle' in s or 'shower' in s or 'yağmur' in s: return 'rain'
    if 'fog' in s or 'mist' in s or 'sis' in s: return 'fog'
    if 'sunny' in s or 'clear' in s or 'açık' in s: return 'clear'
    if 'partly' in s or 'parçalı' in s: return 'pcloudy'
    return 'cloudy'

def sevent_cat(w):
    s = re.sub(r'(day|night)$', '', (w or '').lower())
    return {'clear': 'clear', 'pcloudy': 'pcloudy', 'mcloudy': 'cloudy', 'cloudy': 'cloudy', 'humid': 'fog',
            'lightrain': 'rain', 'oshower': 'rain', 'ishower': 'rain', 'rain': 'rain',
            'lightsnow': 'snow', 'snow': 'snow', 'rainsnow': 'snow', 'ts': 'thunder', 'tsrain': 'thunder'}.get(s, 'cloudy')

def owm_cat(cid):
    c = int(cid) if cid is not None else 803
    if c < 300: return 'thunder'
    if c < 600: return 'rain'
    if c < 700: return 'snow'
    if c < 800: return 'fog'
    if c in (800, 801): return 'clear'
    if c == 802: return 'pcloudy'
    return 'cloudy'

# --------------------------------------------------------------------------- tahmin çekiciler
OM_VARS = 'temperature_2m,precipitation_probability,precipitation,weather_code,wind_speed_10m,relative_humidity_2m,cloud_cover'

def fetch_openmeteo(lat, lon, sids):
    models = {sid: SOURCES[sid]['model'] for sid in sids}
    q = urllib.parse.urlencode({'latitude': f'{lat:.4f}', 'longitude': f'{lon:.4f}', 'hourly': OM_VARS,
                                'models': ','.join(models.values()), 'forecast_days': 7, 'timezone': 'auto'})
    d = get_json('https://api.open-meteo.com/v1/forecast?' + q)
    if 'utc_offset_seconds' in d:
        OFFSET[0] = int(d['utc_offset_seconds'])
    h = d['hourly']; times = h['time']
    out = {}
    for sid, m in models.items():
        def col(v):
            return h.get(f'{v}_{m}') or (h.get(v) if len(models) == 1 else None) or [None] * len(times)
        T, PP, P, W, WS, RH, CC = (col(v) for v in OM_VARS.split(','))
        pts = {}
        for i, t in enumerate(times):
            if T[i] is None: continue
            pts[t] = point(T[i], P[i], PP[i], wmo_cat(W[i]), WS[i], RH[i], CC[i])
        out[sid] = pts
    return out

def fetch_metno(lat, lon):
    d = get_json(f'https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat:.4f}&lon={lon:.4f}',
                 headers={'User-Agent': CONFIG.get('metno_user_agent') or DEFAULT_CONFIG['metno_user_agent']})
    pts = {}
    for e in d['properties']['timeseries']:
        tl = to_local(datetime.strptime(e['time'], '%Y-%m-%dT%H:%M:%SZ'))
        inst = e['data']['instant']['details']
        n1 = e['data'].get('next_1_hours'); n6 = e['data'].get('next_6_hours')
        if n1: span, prec, sym = 1, n1['details'].get('precipitation_amount', 0), n1['summary']['symbol_code']
        elif n6: span, prec, sym = 6, (n6['details'].get('precipitation_amount', 0) or 0) / 6.0, n6['summary']['symbol_code']
        else: continue
        for k in range(span):
            key = hk(tl + timedelta(hours=k))
            if key in pts: continue
            pts[key] = point(inst.get('air_temperature'), prec, None, metno_cat(sym),
                             (inst.get('wind_speed') or 0) * 3.6, inst.get('relative_humidity'), inst.get('cloud_area_fraction'))
    return pts

def fetch_wttr(lat, lon):
    d = get_json(f'https://wttr.in/{lat:.4f},{lon:.4f}?format=j1', timeout=40)
    pts = {}
    for day in d.get('weather', []):
        date = day['date']
        for hb in day.get('hourly', []):
            h0 = int(hb['time']) // 100
            for k in range(3):
                hh = h0 + k
                if hh > 23: continue
                key = f'{date}T{hh:02d}:00'
                pts[key] = point(hb.get('tempC'), fnum(hb.get('precipMM'), 0) / 3.0, hb.get('chanceofrain'),
                                 wwo_cat(hb.get('weatherCode')), hb.get('windspeedKmph'), hb.get('humidity'), hb.get('cloudcover'))
    return pts

SEVEN_PREC = {0: 0, 1: 0.1, 2: 0.6, 3: 2.5, 4: 7, 5: 13, 6: 23, 7: 40, 8: 62, 9: 80}
SEVEN_WIND = {1: 0.5, 2: 6, 3: 20, 4: 34, 5: 50, 6: 75, 7: 103, 8: 130}
def fetch_7timer(lat, lon):
    d = get_json(f'https://www.7timer.info/bin/civil.php?lon={lon:.3f}&lat={lat:.3f}&ac=0&unit=metric&output=json&tzshift=0', timeout=40)
    init = datetime.strptime(d['init'], '%Y%m%d%H')
    pts = {}
    for e in d.get('dataseries', []):
        tl = to_local(init + timedelta(hours=int(e['timepoint'])))
        prec = SEVEN_PREC.get(int(e.get('prec_amount', 0) or 0), 0) if e.get('prec_type', 'none') != 'none' else 0
        cc = int(e.get('cloudcover', 5) or 5)
        rh = fnum(str(e.get('rh2m', '')).replace('%', ''))
        for k in (-1, 0, 1):
            key = hk(tl + timedelta(hours=k))
            if key in pts and k != 0: continue
            pts[key] = point(e.get('temp2m'), prec, None, sevent_cat(e.get('weather')),
                             SEVEN_WIND.get(int((e.get('wind10m') or {}).get('speed', 2) or 2), 6), rh, (cc - 1) / 8.0 * 100)
    return pts

def fetch_owm(lat, lon):
    key = CONFIG.get('openweathermap_key')
    d = get_json(f'https://api.openweathermap.org/data/2.5/forecast?lat={lat:.4f}&lon={lon:.4f}&appid={key}&units=metric')
    pts = {}
    for e in d.get('list', []):
        tl = to_local(datetime.fromtimestamp(e['dt'], timezone.utc).replace(tzinfo=None))
        r3 = fnum((e.get('rain') or {}).get('3h'), 0) + fnum((e.get('snow') or {}).get('3h'), 0)
        for k in range(3):
            pts[hk(tl + timedelta(hours=k))] = point(e['main']['temp'], r3 / 3.0, fnum(e.get('pop'), 0) * 100,
                                                    owm_cat((e.get('weather') or [{}])[0].get('id')),
                                                    (e.get('wind') or {}).get('speed', 0) * 3.6, e['main'].get('humidity'), (e.get('clouds') or {}).get('all'))
    return pts

def fetch_weatherapi(lat, lon):
    key = CONFIG.get('weatherapi_key')
    d = get_json(f'https://api.weatherapi.com/v1/forecast.json?key={key}&q={lat:.4f},{lon:.4f}&days=3&aqi=no&alerts=no')
    pts = {}
    for day in d['forecast']['forecastday']:
        for hb in day['hour']:
            key_ = hb['time'].replace(' ', 'T')[:13] + ':00'
            pts[key_] = point(hb.get('temp_c'), hb.get('precip_mm'), hb.get('chance_of_rain'),
                              text_cat((hb.get('condition') or {}).get('text')), hb.get('wind_kph'), hb.get('humidity'), hb.get('cloud'))
    return pts

# --------------------------------------------------------------------------- durum
STATE = {
    'latest': {},        # sid -> {hk: point}
    'meta': {},          # sid -> {ok, at, err, n}
    'now': None,         # gözlem
    'stats': {},         # compute_stats sonucu
    'hourly': [],        # konsensüs
    'daily': [],
    'sun': {},
    'last_fetch': None,
    'last_obs': None,
    'nowcast_delta': 0.0,
    'metar_station': None,
}
LOCK = threading.RLock()
DB = None
DBLOCK = threading.RLock()

def loc_key():
    L = CONFIG['location']
    return f"{L['lat']:.2f},{L['lon']:.2f}"

def init_db():
    global DB
    DB = sqlite3.connect(DB_FILE, check_same_thread=False)
    DB.executescript('''
    CREATE TABLE IF NOT EXISTS fc(loc TEXT, source TEXT, issued TEXT, target TEXT, lead INT, temp REAL, precip REAL, pop REAL, cat TEXT,
        PRIMARY KEY(loc, source, issued, target));
    CREATE INDEX IF NOT EXISTS fc_target ON fc(loc, target);
    CREATE TABLE IF NOT EXISTS obs(loc TEXT, t TEXT, temp REAL, wet INT, cat TEXT, wind REAL, rh REAL, cloud REAL, verified INT DEFAULT 0,
        PRIMARY KEY(loc, t));
    CREATE TABLE IF NOT EXISTS sc(loc TEXT, source TEXT, issued TEXT, target TEXT, lead INT, bucket INT, temp_err REAL, brier REAL, hit INT,
        PRIMARY KEY(loc, source, issued, target));
    CREATE INDEX IF NOT EXISTS sc_target ON sc(loc, target);
    ''')
    DB.commit()

def active_sources():
    dis = set(CONFIG.get('sources_disabled') or [])
    out = []
    for sid, s in SOURCES.items():
        if sid in dis: continue
        if s.get('key') and not CONFIG.get(s['key']): continue
        out.append(sid)
    return out

def fetch_all():
    L = CONFIG['location']; lat, lon = L['lat'], L['lon']
    sids = active_sources()
    results = {}
    errors = {}
    def run(name, fn):
        try:
            r = fn()
            if name == 'openmeteo':
                results.update(r)
            else:
                results[name] = r
        except Exception as e:
            log.warning('%s alınamadı: %s', name, e)
            if name == 'openmeteo':
                for sid in sids:
                    if SOURCES[sid]['kind'] == 'openmeteo': errors[sid] = str(e)[:120]
            else:
                errors[name] = str(e)[:120]
    om = [s for s in sids if SOURCES[s]['kind'] == 'openmeteo']
    jobs = []
    if om: jobs.append(('openmeteo', lambda: fetch_openmeteo(lat, lon, om)))
    fns = {'metno': fetch_metno, 'wttr': fetch_wttr, '7timer': fetch_7timer, 'owm': fetch_owm, 'weatherapi': fetch_weatherapi}
    for sid in sids:
        k = SOURCES[sid]['kind']
        if k in fns: jobs.append((sid, (lambda f: lambda: f(lat, lon))(fns[k])))
    threads = [threading.Thread(target=run, args=j, daemon=True) for j in jobs]
    for t in threads: t.start()
    for t in threads: t.join(timeout=60)
    issued = hk(now_local())
    at = datetime.now().strftime('%H:%M')
    # kopya tespiti: bölge dışı kalan yerel modeller (örn. KNMI/DMI) Open-Meteo'da ECMWF'ye düşer ve aynı seriyi verir;
    # aynı veriyi iki kez saymamak için sonrakini birleşimden çıkar
    dups = {}
    seen = {}
    for sid in sorted(results, key=lambda x: -SOURCES[x]['prior']):
        pts = results.get(sid)
        if not pts: continue
        keys = sorted(pts)[:48]
        sig = tuple((k, round(pts[k]['temp'] or 0, 1), round(pts[k]['precip'] or 0, 2)) for k in keys)
        if sig in seen:
            dups[sid] = seen[sig]
        else:
            seen[sig] = sid
    for sid in dups: results.pop(sid, None)
    with LOCK:
        for sid in sids:
            pts = results.get(sid)
            if pts:
                STATE['latest'][sid] = pts
                STATE['meta'][sid] = {'ok': True, 'at': at, 'err': '', 'n': len(pts)}
            elif sid in dups:
                STATE['latest'].pop(sid, None)
                STATE['meta'][sid] = {'ok': False, 'at': at, 'err': f"{SOURCES[dups[sid]]['name']} ile birebir aynı (bölge dışı) — sayılmadı", 'n': 0, 'dup_of': dups[sid]}
            else:
                m = STATE['meta'].get(sid, {})
                STATE['meta'][sid] = {'ok': False, 'at': m.get('at'), 'err': errors.get(sid, 'veri yok'), 'n': m.get('n', 0)}
        for sid in list(STATE['latest'].keys()):
            if sid not in sids:
                STATE['latest'].pop(sid, None); STATE['meta'].pop(sid, None)
        STATE['last_fetch'] = datetime.now().strftime('%d.%m %H:%M')
    store_forecasts(issued, {s: results[s] for s in results if results.get(s)})
    save_latest()
    log.info('tahminler yenilendi: %d/%d kaynak', len([s for s in sids if results.get(s)]), len(sids))

def store_forecasts(issued, results):
    loc = loc_key()
    rows = []
    for sid, pts in results.items():
        for t, p in pts.items():
            lead = hours_between(issued, t)
            if lead < 0 or lead > 72 or p['temp'] is None: continue
            rows.append((loc, sid, issued, t, lead, p['temp'], p['precip'], p['pop'], p['cat']))
    with DBLOCK:
        DB.executemany('INSERT OR IGNORE INTO fc VALUES(?,?,?,?,?,?,?,?,?)', rows)
        DB.commit()

def save_latest():
    try:
        with LOCK:
            data = {'latest': STATE['latest'], 'meta': STATE['meta'], 'sun': STATE['sun'], 'offset': OFFSET[0],
                    'last_fetch': STATE['last_fetch'], 'loc': loc_key()}
        with open(LATEST_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f)
    except Exception as e:
        log.warning('latest kaydedilemedi: %s', e)

def load_latest():
    try:
        with open(LATEST_FILE, encoding='utf-8') as f:
            data = json.load(f)
        if data.get('loc') != loc_key(): return
        STATE['latest'] = data.get('latest', {}); STATE['meta'] = data.get('meta', {})
        STATE['sun'] = data.get('sun', {}); STATE['last_fetch'] = data.get('last_fetch')
        if data.get('offset') is not None: OFFSET[0] = data['offset']
    except Exception:
        pass

# --------------------------------------------------------------------------- gözlem
COVER_PCT = {'CLR': 5, 'SKC': 0, 'CAVOK': 5, 'NSC': 10, 'NCD': 5, 'FEW': 20, 'SCT': 45, 'BKN': 75, 'OVC': 100, 'OVX': 100, 'VV': 100}

def find_metar_station(lat, lon):
    d = get_json(f'https://aviationweather.gov/api/data/metar?bbox={lat-1.2:.2f},{lon-1.5:.2f},{lat+1.2:.2f},{lon+1.5:.2f}&format=json')
    best = None
    for m in d:
        if m.get('temp') is None or m.get('lat') is None: continue
        dist = math.hypot((m['lat'] - lat) * 111, (m['lon'] - lon) * 111 * math.cos(math.radians(lat)))
        if best is None or dist < best[0]:
            best = (dist, m['icaoId'], m.get('name', ''))
    return best

def parse_metar(m):
    wx = (m.get('wxString') or '').upper()
    wet = bool(re.search(r'(RA|DZ|SN|SG|PL|GR|GS|UP|TS|SH)', wx))
    cover = 0
    for c in (m.get('clouds') or []):
        cover = max(cover, COVER_PCT.get(c.get('cover', ''), 0))
    if not m.get('clouds'):
        cover = COVER_PCT.get((m.get('cover') or 'SCT').upper(), 45)
    if 'TS' in wx: cat = 'thunder'
    elif re.search(r'(SN|SG|PL|GR|GS)', wx): cat = 'snow'
    elif wet: cat = 'rain'
    elif 'FG' in wx: cat = 'fog'
    elif cover < 15: cat = 'clear'
    elif cover < 60: cat = 'pcloudy'
    else: cat = 'cloudy'
    temp, dewp = fnum(m.get('temp')), fnum(m.get('dewp'))
    rh = None
    if temp is not None and dewp is not None:
        a, b = 17.625, 243.04
        rh = 100 * math.exp(a * dewp / (b + dewp)) / math.exp(a * temp / (b + temp))
    return {'temp': temp, 'wet': wet, 'cat': cat, 'wind': fnum(m.get('wspd'), 0) * 1.852, 'rh': rh, 'cloud': cover,
            'raw': m.get('rawOb', ''), 'station': m.get('icaoId'), 'station_name': m.get('name', ''),
            'obs_time': to_local(datetime.fromtimestamp(m['obsTime'], timezone.utc).replace(tzinfo=None)).strftime('%H:%M') if m.get('obsTime') else None}

def update_observation():
    L = CONFIG['location']; lat, lon = L['lat'], L['lon']
    metar = om = None
    st = CONFIG.get('metar_station') or STATE.get('metar_station')
    try:
        if not st:
            best = find_metar_station(lat, lon)
            if best:
                st = best[1]; STATE['metar_station'] = st
                log.info('METAR istasyonu: %s (%s, %.0f km)', best[1], best[2], best[0])
        if st:
            d = get_json(f'https://aviationweather.gov/api/data/metar?ids={st}&format=json')
            if d: metar = parse_metar(d[0])
    except Exception as e:
        log.warning('METAR alınamadı: %s', e)
    try:
        d = get_json(f'https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}'
                     f'&current=temperature_2m,precipitation,weather_code,wind_speed_10m,cloud_cover,relative_humidity_2m,apparent_temperature&daily=sunrise,sunset&forecast_days=8&timezone=auto')
        if 'utc_offset_seconds' in d: OFFSET[0] = int(d['utc_offset_seconds'])
        if d.get('daily'):
            STATE['sun'] = {t[:10]: (r[11:16], s_[11:16]) for t, r, s_ in zip(d['daily']['time'], d['daily']['sunrise'], d['daily']['sunset'])}
        c = d['current']
        om = {'temp': c.get('temperature_2m'), 'feels': c.get('apparent_temperature'), 'precip': c.get('precipitation') or 0,
              'cat': wmo_cat(c.get('weather_code')), 'wind': c.get('wind_speed_10m'), 'rh': c.get('relative_humidity_2m'), 'cloud': c.get('cloud_cover')}
        om['wet'] = om['precip'] > 0.05 or om['cat'] in WET
    except Exception as e:
        log.warning('anlık veri alınamadı: %s', e)
    if not metar and not om:
        return
    # birleştir: gerçek istasyon (METAR) önce gelir, boşlukları Open-Meteo analizi doldurur
    temp = om['temp'] if om and om.get('temp') is not None else (metar['temp'] if metar else None)
    if metar and om and metar['temp'] is not None and om.get('temp') is not None and abs(metar['temp'] - om['temp']) > 2.0:
        temp = metar['temp']     # analiz istasyondan çok sapıyorsa istasyona güven
    wet = bool((metar and metar['wet']) or (om and om['wet']))
    if metar and metar['wet']: cat = metar['cat']
    elif om and om['wet']: cat = om['cat']
    elif metar: cat = metar['cat']
    else: cat = om['cat']
    rec = {'t': hk(now_local()), 'temp': temp, 'wet': wet, 'cat': cat,
           'wind': (metar or om).get('wind'), 'rh': (metar['rh'] if metar and metar['rh'] is not None else (om or {}).get('rh')),
           'cloud': (metar or om).get('cloud'), 'feels': (om or {}).get('feels'),
           'station': metar['station'] if metar else None, 'station_name': metar['station_name'] if metar else None,
           'metar_raw': metar['raw'] if metar else None, 'metar_time': metar['obs_time'] if metar else None,
           'sources': [s for s, v in (('METAR', metar), ('Open-Meteo', om)) if v], 'at': datetime.now().strftime('%H:%M')}
    with LOCK:
        STATE['now'] = rec
        STATE['last_obs'] = rec['at']
    with DBLOCK:
        loc = loc_key()
        old = DB.execute('SELECT wet, cat FROM obs WHERE loc=? AND t=?', (loc, rec['t'])).fetchone()
        wet_i = 1 if (wet or (old and old[0])) else 0
        cat_s = cat if (wet or not old or not old[0]) else old[1]
        DB.execute('INSERT OR REPLACE INTO obs(loc,t,temp,wet,cat,wind,rh,cloud,verified) VALUES(?,?,?,?,?,?,?,?,0)',
                   (loc, rec['t'], temp, wet_i, cat_s, rec['wind'], rec['rh'], rec['cloud']))
        DB.commit()

# --------------------------------------------------------------------------- doğrulama ve puanlama
def verify():
    loc = loc_key(); cur = hk(now_local())
    with DBLOCK:
        pending = DB.execute('SELECT t, temp, wet, cat FROM obs WHERE loc=? AND verified=0 AND t<?', (loc, cur)).fetchall()
        n = 0
        for t, otemp, owet, ocat in pending:
            rows = DB.execute('SELECT source, issued, lead, temp, precip, pop, cat FROM fc WHERE loc=? AND target=?', (loc, t)).fetchall()
            o3 = 'yagis' if owet else cat3(ocat)
            for sid, issued, lead, ftemp, fprec, fpop, fcat in rows:
                p = prob({'precip': fprec, 'pop': fpop, 'cat': fcat})
                terr = abs(ftemp - otemp) if (ftemp is not None and otemp is not None) else None
                brier = (p - (1 if owet else 0)) ** 2
                hit = 1 if cat3(fcat) == o3 else 0
                DB.execute('INSERT OR REPLACE INTO sc VALUES(?,?,?,?,?,?,?,?,?)', (loc, sid, issued, t, lead, bucket_of(lead), terr, brier, hit))
                n += 1
            DB.execute('UPDATE obs SET verified=1 WHERE loc=? AND t=?', (loc, t))
        DB.commit()
    if n:
        log.info('doğrulama: %d saat, %d tahmin puanlandı', len(pending), n)
    return n

def skill_from(mae, brier, hit):
    return 100 * (0.4 * max(0.0, 1 - (mae or 0) / 4.0) + 0.4 * (1 - brier) + 0.2 * hit)

def compute_stats():
    loc = loc_key()
    since = hk(now_local() - timedelta(days=int(CONFIG.get('stats_days', 14))))
    agg = defaultdict(lambda: {'n': 0, 'te': 0.0, 'tn': 0, 'br': 0.0, 'hit': 0})
    with DBLOCK:
        rows = DB.execute('SELECT source, bucket, temp_err, brier, hit FROM sc WHERE loc=? AND target>=?', (loc, since)).fetchall()
        bias_rows = DB.execute('''SELECT f.source, AVG(f.temp - o.temp), COUNT(*) FROM fc f JOIN obs o ON o.loc=f.loc AND o.t=f.target
                                  WHERE f.loc=? AND f.lead<=6 AND f.target>=? AND o.temp IS NOT NULL GROUP BY f.source''',
                               (loc, hk(now_local() - timedelta(days=3)))).fetchall()
        days_rows = DB.execute('SELECT COUNT(DISTINCT substr(target,1,10)) FROM sc WHERE loc=?', (loc,)).fetchone()
    for sid, b, te, br, hit in rows:
        for key in ((sid, b), (sid, None)):
            a = agg[key]; a['n'] += 1; a['br'] += br; a['hit'] += hit
            if te is not None: a['te'] += te; a['tn'] += 1
    def fin(a):
        if not a['n']: return None
        mae = a['te'] / a['tn'] if a['tn'] else 0
        brier = a['br'] / a['n']; hit = a['hit'] / a['n']
        return {'n': a['n'], 'mae': round(mae, 2), 'brier': round(brier, 3), 'hit': round(hit * 100), 'skill': round(skill_from(mae, brier, hit), 1)}
    by_source, by_bucket = {}, {}
    for sid in SOURCES:
        by_source[sid] = fin(agg[(sid, None)]) if (sid, None) in agg else None
        by_bucket[sid] = {b: fin(agg[(sid, b)]) for b in range(6) if (sid, b) in agg}
    bias = {sid: (round(b, 2) if n >= 6 else 0.0) for sid, b, n in bias_rows}
    eff = {}
    for sid, s in SOURCES.items():
        st = by_source.get(sid)
        n = st['n'] if st else 0
        e = (s['prior'] * PRIOR_K + (st['skill'] if st else 0) * n) / (PRIOR_K + n)
        eff[sid] = round(e, 1)
    with LOCK:
        STATE['stats'] = {'by_source': by_source, 'by_bucket': by_bucket, 'bias': bias, 'eff': eff,
                          'days': days_rows[0] if days_rows else 0, 'since': since}

def weight(sid, lead):
    st = STATE['stats'] or {}
    s = SOURCES[sid]
    b = bucket_of(lead)
    bs = (st.get('by_bucket') or {}).get(sid, {}).get(b)
    if bs and bs['n'] >= 8:
        e = (s['prior'] * PRIOR_K + bs['skill'] * bs['n']) / (PRIOR_K + bs['n'])
    else:
        e = (st.get('eff') or {}).get(sid, s['prior'])
    return (e / 100.0) ** 3

def is_night(t):
    d = t[:10]; hhmm = t[11:16]
    sun = STATE['sun'].get(d)
    if sun: return not (sun[0] <= hhmm < sun[1])
    return not ('06:00' <= hhmm < '19:00')

def build_consensus():
    now = now_local(); nowk = hk(now)
    with LOCK:
        latest = {sid: pts for sid, pts in STATE['latest'].items() if sid in active_sources()}
        bias = (STATE['stats'] or {}).get('bias', {})
        obs = STATE['now']
    out = []
    for i in range(0, 168):
        k = hk(now + timedelta(hours=i))
        entries = []
        for sid, pts in latest.items():
            p = pts.get(k)
            if not p or p['temp'] is None: continue
            w = weight(sid, i)
            if w <= 0: continue
            entries.append((sid, w, p, p['temp'] - bias.get(sid, 0.0)))
        if not entries: continue
        W = sum(e[1] for e in entries)
        temp = sum(w * t for _, w, _, t in entries) / W
        std = math.sqrt(sum(w * (t - temp) ** 2 for _, w, _, t in entries) / W)
        temps = [t for *_, t in entries]
        P = sum(w * prob(p) for _, w, p, _ in entries) / W
        votes = defaultdict(float)
        for _, w, p, _ in entries: votes[p['cat']] += w
        wet_w = sum(votes[c] for c in WET)
        if P >= 0.45:
            wet_votes = {c: votes[c] for c in WET if votes[c] > 0}
            cat = max(wet_votes, key=wet_votes.get) if wet_votes else 'rain'
            share = (wet_votes.get(cat, 0) or W * P) / W
        else:
            dry = defaultdict(float)
            for c, v in votes.items(): dry['cloudy' if c in WET else c] += v
            cat = max(dry, key=dry.get)
            share = dry[cat] / W
        rain_agree = 1 - 2 * min(P, 1 - P)
        conf = 0.35 * (1 - min(std / 4.0, 1)) + 0.35 * rain_agree + 0.30 * share
        def wavg(key):
            vals = [(w, p[key]) for _, w, p, _ in entries if p.get(key) is not None]
            return sum(w * v for w, v in vals) / sum(w for w, _ in vals) if vals else None
        out.append({'t': k, 'lead': i, 'temp': temp, 'tmin': min(temps), 'tmax': max(temps), 'std': round(std, 2),
                    'rain': P * 100, 'cat': cat, 'conf': conf * 100, 'precip': wavg('precip') or 0,
                    'wind': wavg('wind'), 'rh': wavg('rh'), 'cloud': wavg('cloud'), 'n': len(entries), 'night': is_night(k),
                    'wet_share': wet_w / W * 100})
    delta = 0.0
    if obs and obs.get('temp') is not None and out and out[0]['t'] == nowk:
        delta = max(-4.0, min(4.0, obs['temp'] - out[0]['temp']))
        for h in out:
            adj = delta * math.exp(-h['lead'] / 4.0)
            h['temp'] += adj; h['tmin'] += adj; h['tmax'] += adj
        if obs.get('wet'):
            # şu an gerçekten yağıyorsa modeller ne derse desin ilk saatleri düzelt
            wet_cat = obs['cat'] if obs['cat'] in WET else 'rain'
            for j, bump in ((0, 92), (1, 65), (2, 45)):
                if j < len(out):
                    out[j]['rain'] = max(out[j]['rain'], bump)
                    if j == 0: out[j]['cat'] = wet_cat
        elif obs.get('cat') and out[0]['rain'] < 50:
            out[0]['cat'] = obs['cat']
    for h in out:
        for key in ('temp', 'tmin', 'tmax', 'rain', 'conf', 'precip', 'wind', 'rh', 'cloud', 'wet_share'):
            if h.get(key) is not None: h[key] = round(h[key], 1)
    with LOCK:
        STATE['hourly'] = out
        STATE['nowcast_delta'] = round(delta, 1)
        STATE['daily'] = build_daily(out)

def build_daily(hours):
    days = defaultdict(list)
    for h in hours: days[h['t'][:10]].append(h)
    out = []
    for d in sorted(days):
        hs = days[d]
        if len(hs) < 3: continue
        temps = [h['temp'] for h in hs]
        ps = [h['rain'] / 100 for h in hs]
        prod = 1.0
        for p in ps: prod *= (1 - p) ** (1 / 12)
        rain = max(max(ps), 1 - prod) * 100
        day_hs = [h for h in hs if 8 <= int(h['t'][11:13]) <= 20] or hs
        wet_hs = [h for h in day_hs if h['rain'] >= 50]
        votes = defaultdict(int)
        for h in (wet_hs or day_hs): votes[h['cat']] += 1
        cat = max(votes, key=votes.get)
        out.append({'date': d, 'tmin': round(min(temps), 1), 'tmax': round(max(temps), 1), 'rain': round(rain),
                    'cat': cat, 'conf': round(sum(h['conf'] for h in hs) / len(hs)), 'precip': round(sum(h['precip'] for h in hs), 1),
                    'wind': round(max((h['wind'] or 0) for h in hs)), 'hours': len(hs), 'n': round(sum(h['n'] for h in hs) / len(hs))})
    return out

def prune():
    cutoff = hk(now_local() - timedelta(days=int(CONFIG.get('keep_days', 45))))
    with DBLOCK:
        DB.execute('DELETE FROM fc WHERE target<?', (cutoff,))
        DB.execute('DELETE FROM obs WHERE t<?', (cutoff,))
        DB.execute('DELETE FROM sc WHERE target<?', (cutoff,))
        DB.commit()

# --------------------------------------------------------------------------- zamanlayıcı
REFRESH_EVENT = threading.Event()
def scheduler():
    last_fetch = last_obs = 0
    last_prune = 0
    while True:
        try:
            t = time.time()
            if t - last_fetch >= CONFIG.get('fetch_minutes', 30) * 60 or REFRESH_EVENT.is_set():
                REFRESH_EVENT.clear()
                fetch_all(); last_fetch = time.time()
                update_observation(); last_obs = time.time()
            elif t - last_obs >= CONFIG.get('obs_minutes', 20) * 60:
                update_observation(); last_obs = time.time()
            if verify() or not STATE['stats']:
                compute_stats()
            build_consensus()
            if t - last_prune > 6 * 3600:
                prune(); last_prune = t
        except Exception as e:
            log.exception('zamanlayıcı hatası: %s', e)
        REFRESH_EVENT.wait(30)

def detect_location():
    try:
        d = get_json('http://ip-api.com/json/?fields=status,city,regionName,lat,lon')
        if d.get('status') == 'success':
            return {'name': d.get('city') or d.get('regionName') or 'Konum', 'lat': float(d['lat']), 'lon': float(d['lon'])}
    except Exception as e:
        log.warning('IP konumu alınamadı: %s', e)
    return {'name': 'İstanbul', 'lat': 41.01, 'lon': 28.95}

def set_location(name, lat, lon):
    with LOCK:
        CONFIG['location'] = {'name': name, 'lat': float(lat), 'lon': float(lon)}
        save_config()
        STATE['latest'] = {}; STATE['meta'] = {}; STATE['now'] = None; STATE['hourly'] = []; STATE['daily'] = []
        STATE['stats'] = {}; STATE['metar_station'] = None; STATE['sun'] = {}
    OFFSET[0] = None
    REFRESH_EVENT.set()

# --------------------------------------------------------------------------- HTTP
def api_state():
    with LOCK:
        sids = active_sources()
        st = STATE['stats'] or {}
        nowk = hk(now_local())
        srcs = []
        for sid in sids:
            s = SOURCES[sid]; m = STATE['meta'].get(sid, {})
            pts = STATE['latest'].get(sid, {})
            nxt = []
            for i in range(0, 13):
                p = pts.get(hk(now_local() + timedelta(hours=i)))
                nxt.append({'temp': p['temp'], 'rain': round(prob(p) * 100), 'cat': p['cat']} if p else None)
            bs = (st.get('by_source') or {}).get(sid)
            srcs.append({'id': sid, 'name': s['name'], 'org': s['org'], 'prior': s['prior'], 'ok': m.get('ok', False), 'at': m.get('at'), 'dup_of': m.get('dup_of'),
                         'err': m.get('err', ''), 'eff': (st.get('eff') or {}).get(sid, s['prior']), 'weight': round(weight(sid, 1), 3),
                         'stats': bs, 'bias': (st.get('bias') or {}).get(sid, 0.0), 'next': nxt,
                         'buckets': (st.get('by_bucket') or {}).get(sid, {})})
        wsum = sum(x['weight'] for x in srcs if x['ok']) or 1
        for x in srcs: x['share'] = round(100 * x['weight'] / wsum, 1) if x['ok'] else 0
        srcs.sort(key=lambda x: (-x['ok'], -x['eff']))
        return {'version': APP_VERSION, 'location': CONFIG['location'], 'now': STATE['now'], 'hourly': STATE['hourly'][:72],
                'daily': STATE['daily'], 'sources': srcs, 'last_fetch': STATE['last_fetch'], 'last_obs': STATE['last_obs'],
                'nowcast_delta': STATE['nowcast_delta'], 'stats_days': st.get('days', 0), 'stats_window': CONFIG.get('stats_days', 14),
                'buckets': BUCKETS, 'server_time': now_local().strftime('%d.%m.%Y %H:%M'), 'now_key': nowk,
                'metar_station': CONFIG.get('metar_station') or STATE.get('metar_station'), 'sun': STATE['sun']}

def api_hour(t):
    with LOCK:
        lead = max(0, hours_between(hk(now_local()), t))
        rows = []
        for sid in active_sources():
            p = STATE['latest'].get(sid, {}).get(t)
            if not p: continue
            rows.append({'id': sid, 'name': SOURCES[sid]['name'], 'temp': p['temp'], 'precip': p['precip'], 'pop': p['pop'],
                         'rain': round(prob(p) * 100), 'cat': p['cat'], 'wind': p['wind'], 'rh': p['rh'], 'cloud': p['cloud'],
                         'weight': round(weight(sid, lead), 3)})
        wsum = sum(r['weight'] for r in rows) or 1
        for r in rows: r['share'] = round(100 * r['weight'] / wsum, 1)
        rows.sort(key=lambda r: -r['weight'])
        cons = next((h for h in STATE['hourly'] if h['t'] == t), None)
        return {'t': t, 'lead': lead, 'sources': rows, 'consensus': cons, 'bucket': BUCKETS[bucket_of(lead)]}

def api_history(days=3):
    """Son günlerin saatlik gözlemi + o saat için verilmiş tahminlerin kaynak bazlı puanları."""
    loc = loc_key(); since = hk(now_local() - timedelta(days=days))
    with DBLOCK:
        obs = DB.execute('SELECT t, temp, wet, cat FROM obs WHERE loc=? AND t>=? ORDER BY t', (loc, since)).fetchall()
        sc = DB.execute('''SELECT target, source, AVG(temp_err), AVG(brier), AVG(hit) FROM sc WHERE loc=? AND target>=? AND lead BETWEEN 1 AND 6
                           GROUP BY target, source''', (loc, since)).fetchall()
    per = defaultdict(dict)
    for t, sid, te, br, hit in sc: per[t][sid] = {'mae': te, 'brier': br, 'hit': hit}
    return {'obs': [{'t': t, 'temp': temp, 'wet': bool(w), 'cat': c} for t, temp, w, c in obs], 'scores': per}

def geocode(q):
    d = get_json('https://geocoding-api.open-meteo.com/v1/search?' + urllib.parse.urlencode({'name': q, 'count': 8, 'language': 'tr', 'format': 'json'}))
    out = []
    for r in d.get('results', []) or []:
        label = ', '.join(x for x in (r.get('name'), r.get('admin1'), r.get('country')) if x)
        out.append({'name': r.get('name'), 'label': label, 'lat': r['latitude'], 'lon': r['longitude']})
    return out

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
        elif isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        try:
            if u.path in ('/', '/index.html'):
                with open(APP_HTML, encoding='utf-8') as f:
                    return self._send(200, f.read(), 'text/html; charset=utf-8')
            if u.path == '/api/ping': return self._send(200, {'ok': True, 'version': APP_VERSION})
            if u.path == '/api/state': return self._send(200, api_state())
            if u.path == '/api/hour': return self._send(200, api_hour(q.get('t', [hk(now_local())])[0]))
            if u.path == '/api/history': return self._send(200, api_history(int(q.get('days', ['3'])[0])))
            if u.path == '/api/geocode': return self._send(200, geocode(q.get('q', [''])[0]))
            if u.path == '/api/refresh':
                REFRESH_EVENT.set(); return self._send(200, {'ok': True})
            if u.path == '/api/config':
                return self._send(200, {k: v for k, v in CONFIG.items() if 'key' not in k})
            return self._send(404, {'error': 'yok'})
        except Exception as e:
            log.exception('GET %s', self.path)
            return self._send(500, {'error': str(e)})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = max(0, min(int(self.headers.get('Content-Length') or 0), 65536))
            if n and 'application/json' not in (self.headers.get('Content-Type') or '').lower():
                return self._send(415, {'error': 'json gerekli'})
            body = json.loads(self.rfile.read(n).decode('utf-8') or '{}') if n else {}
            if not isinstance(body, dict): raise ValueError('nesne gerekli')
            if u.path == '/api/config':
                for k, v in body.items():
                    if k in ('fetch_minutes', 'obs_minutes', 'stats_days'):
                        if type(v) is not int or v < 1: raise ValueError(k)
                    elif k == 'sources_disabled':
                        if not isinstance(v, list): raise ValueError(k)
                    elif not isinstance(v, str): raise ValueError(k)
        except ValueError as e:
            return self._send(400, {'error': str(e)})
        try:
            if u.path == '/api/location':
                set_location(body.get('name') or 'Konum', body['lat'], body['lon'])
                return self._send(200, {'ok': True, 'location': CONFIG['location']})
            if u.path == '/api/refresh':
                REFRESH_EVENT.set(); return self._send(200, {'ok': True})
            if u.path == '/api/config':
                allowed = {'fetch_minutes', 'obs_minutes', 'metar_station', 'openweathermap_key', 'weatherapi_key', 'sources_disabled', 'stats_days', 'metno_user_agent'}
                for k, v in body.items():
                    if k in allowed: CONFIG[k] = v
                save_config(); STATE['metar_station'] = None; REFRESH_EVENT.set()
                return self._send(200, {'ok': True})
            return self._send(404, {'error': 'yok'})
        except Exception as e:
            log.exception('POST %s', self.path)
            return self._send(500, {'error': str(e)})

def main():
    load_config()
    L = CONFIG.get('location') or {}
    if not L.get('lat') or not L.get('lon'):
        CONFIG['location'] = detect_location(); save_config()
        log.info('konum IP üzerinden bulundu: %s', CONFIG['location'])
    init_db()
    load_latest()
    threading.Thread(target=scheduler, daemon=True).start()
    # host virgulle birden cok adres alabilir (or. "192.168.1.10,127.0.0.1")
    srvs = [ThreadingHTTPServer((h.strip(), int(CONFIG['port'])), Handler) for h in str(CONFIG['host']).split(',')]
    for ek in srvs[1:]:
        threading.Thread(target=ek.serve_forever, daemon=True).start()
    srv = srvs[0]
    log.info('Hava Kâhini v%s → http://localhost:%s/  (%s)', APP_VERSION, CONFIG['port'], CONFIG['location'].get('name'))
    if CONFIG.get('open_browser_on_start'):
        threading.Timer(1.5, lambda: webbrowser.open(f"http://localhost:{CONFIG['port']}/")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == '__main__':
    main()
