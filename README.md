# Mapy offline

Mapy całych krajów i regionów w plikach PMTiles, do pracy bez internetu w aplikacji SunTimer i innych aplikacjach autora. Nowe wydanie powstaje mniej więcej raz na kwartał.

*Offline maps of whole countries and regions as PMTiles files, built from OpenStreetMap about once a quarter.*

- **Pliki:** zakładka [Releases](https://github.com/SlowikInspiruje/mapy-offline/releases). `index.json` to spis regionów z rozmiarem, sumą SHA-256 i obrysem; opis pól jest na początku `regions.py`.
- **Format:** PMTiles v3, kafelki wektorowe w schemacie OpenMapTiles, przybliżenia 6–14, nazwy `name`, `name:latin`, `name:pl`, `name:en`.
- **Budowa:** `regions.py` (Planetiler, dane z Geofabrik) uruchamiany przez `.github/workflows/maps.yml`: Actions → Mapy → Run workflow.

## Licencje
- Dane map: © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), ODbL 1.0.
- Schemat map: © [OpenMapTiles](https://openmaptiles.org), CC-BY 4.0.
- Nazwy uzupełnione z Wikidanych (CC0), wody na małych przybliżeniach z Natural Earth (domena publiczna).

Podpis „© OpenMapTiles © OpenStreetMap contributors” musi być widoczny na każdej mapie zrobionej z tych plików.
