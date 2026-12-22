# Weather Oracle (Hava Kâhini)

**Twelve forecasts, one answer, weighted by who has actually been right.** A self-hosted weather dashboard that scores every source against real airport observations and trusts the accurate ones more.

![Python](https://img.shields.io/badge/python-standard%20library%20only-3776AB) ![Storage](https://img.shields.io/badge/storage-SQLite-003B57) ![License](https://img.shields.io/badge/license-MIT-green)

![Dashboard](docs/screenshot.png)

## How it works

1. **Collect.** Forecasts are fetched every 30 minutes from ECMWF, ICON, UKMO, GFS, ARPEGE, KNMI, DMI, JMA and GEM (via Open-Meteo), plus MET Norway, wttr.in and 7Timer!. OpenWeatherMap and WeatherAPI are optional, with your own key.
2. **Observe.** Real conditions come from the nearest airport's METAR reports, supported by Open-Meteo.
3. **Score.** Each past forecast is compared with what happened, per source and per lead time.
4. **Combine.** The blended forecast weights each source by its recent accuracy and shows how much the sources agree.

Click any hour to see what each source said about it.

## Run

Requires Python 3 and nothing else.

```powershell
python hava_server.py
```

Open <http://localhost:8792>. The location is guessed from your IP on first start and can be changed in the page. Settings are saved to `config.json`.

On Windows, `BASLAT.bat` starts it in the background and `OTOMATIK_BASLATMA_KUR.bat` adds it to startup.

> **Security:** the server listens on `127.0.0.1` by default and has no login. If you change `host`, expose it only on a network you trust.

The interface is in Turkish.

## Türkçe

12 hava tahmini kaynağını toplayan, her birini havalimanı gözlemleriyle (METAR) puanlayan ve isabetli olana daha çok güvenen hava paneli. Yalnız Python gerekir. Varsayılan olarak yalnız bu bilgisayardan açılır.

## License

[MIT](LICENSE). Weather data belongs to its providers; check their terms before heavy or commercial use.
