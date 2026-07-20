# unraid-video-preload

Indexer/Preloader fuer Videodateien auf Unraid.

Das Skript scannt rekursiv die Ordner `Filme` und `Serien`, schreibt fuer jede Videodatei einen Preload-Cache auf SSD und verwaltet Metadaten in SQLite.

- Head-Segment: erste 50 MiB
- Tail-Segment: letzte 1 MiB

## Standardpfade

- Indexer Source-Root Basis: `/mnt/user0/Share1/Multimedia` (Array-fokussiert)
- FUSE Source-Root Basis: `/mnt/user/Share1/Multimedia` (sichtbar inkl. neuer Cache-Pool-Dateien)
- Gescannte Unterordner: `Filme`, `Serien`
- Cache-Root: `/mnt/disks/Video-Preload-Cache/preload-cache`
- Datenbank: `<cache-root>/state/index.db`

## Nutzung

```bash
cd /mnt/user/appdata/apps/unraid-video-preload
python3 video_preload_indexer.py --verbose
```

Dry-Run (keine Segment-Schreiboperationen):

```bash
python3 video_preload_indexer.py --dry-run --verbose
```

Im Dry-Run wird die zentrale `files`-Tabelle in der DB gepflegt (inkl. Cache-Status)
und eine Empfehlung ausgegeben,
welche Cache-Groesse pro Datei bei 25% freiem SSD-Speicher sinnvoll ist.

Beispiel:

```bash
python3 video_preload_indexer.py --dry-run
```

Alternative Source-Roots:

```bash
python3 video_preload_indexer.py \
  --source-root /mnt/user0/Share1/Multimedia/Filme \
  --source-root /mnt/user0/Share1/Multimedia/Serien
```

## Hinweise

- Fuer HDD-Spinup-Bridge ist spaeter ein FUSE-Layer notwendig, der beim Lesen Anfang/Ende aus diesem Cache liefert.
- Der Indexer implementiert nur den Index-/Preload-Schritt.
- Die JSON-Zusammenfassung enthaelt unter `recommendations` die empfohlene Cache-Groesse pro Datei und den Wachstumspuffer fuer neue Dateien.

## FUSE Overlay

Das Skript `video_preload_fuse_mount.py` mountet einen read-only Overlay-Pfad, der
beim Lesen Head/Tail-Bereiche aus dem Preload-Cache liefert und den Mittelteil
direkt aus der Originaldatei liest.

Beim `open` einer Datei wird zusaetzlich immer ein kleiner Hintergrund-Read auf
der Originaldatei gestartet, damit der HDD-Spin-up parallel zur Wiedergabe aus
dem SSD-Head erfolgen kann.

### Voraussetzungen

- FUSE auf Unraid installiert/aktiv.
- Python Modul `fusepy` verfuegbar.

Installation:

```bash
python3 -m pip install --upgrade fusepy
```

### Beispielstart

Mountpoint vorbereiten:

```bash
mkdir -p /mnt/disks/Video-Preload-Cache/multimedia-fuse
```

FUSE starten:

```bash
python3 video_preload_fuse_mount.py \
  --mount-point /mnt/disks/Video-Preload-Cache/multimedia-fuse \
  --source-root /mnt/user/Share1/Multimedia/Filme \
  --source-root /mnt/user/Share1/Multimedia/Serien \
  --db-path /mnt/disks/Video-Preload-Cache/preload-cache/state/index.db
```

Empfohlene Trennung auf Unraid:

- Indexer gegen `/mnt/user0/...` laufen lassen, damit nur Array-Dateien fuer Preload erfasst werden.
- FUSE-Mount gegen `/mnt/user/...` laufen lassen, damit Jellyfin auch neue Dateien sieht,
  die noch auf dem Cache-Pool liegen (diese werden dann einfach ohne Head/Tail-Cache gelesen,
  bis der naechste Index-Lauf sie auf dem Array erfasst).

Der Mount zeigt auf oberster Ebene die Source-Root-Namen (z. B. `Filme`, `Serien`).

Unmount:

```bash
fusermount -u /mnt/disks/Video-Preload-Cache/multimedia-fuse
```
