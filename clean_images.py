#!/usr/bin/env python3
import os
import shutil
import json
import logging
import hashlib
from dataclasses import dataclass
from typing import List, Dict, Tuple, Optional
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone

from html_report import write_html_report, HtmlImageEntry, make_thumbnail

from PIL import Image, ImageOps, ImageFile
import numpy as np
from skimage.filters import sobel

# Defekte JPEGs trotzdem laden
ImageFile.LOAD_TRUNCATED_IMAGES = True

LOGFILE = "deduplicate.log"


# ---------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------
@dataclass
class Config:
    edge_weight: float = 4.0
    segment_sigma: float = 3.0
    max_dim: int = 1024
    workers: int = 4
    verbose: bool = True
    dry_run: bool = False
    prefer_exif_time: bool = True


CFG = Config()
LOGGER: Optional[logging.Logger] = None


# ---------------------------------------------------------
# Datenmodell
# ---------------------------------------------------------
@dataclass
class PhotoInfo:
    filename: str
    path: str
    time_key: str
    size_bytes: int
    width: int
    height: int
    quality_score: float
    segment_suspect: bool
    load_failed: bool

    # Bildinhalt-Features
    detail: float = 0.0          # effektiver Detailgrad (für Score)
    detail_raw: float = 0.0      # ungefilterte Laplace-Detailmetrik
    flat_fraction: float = 0.0   # Anteil "flacher" Zeilen (0–1)
    gray_std: float = 0.0        # globale Helligkeits-Std
    heatmap_path: str = ""
    file_hash: str = ""
    note: str = ""

    @property
    def pixels(self) -> int:
        return self.width * self.height

    @property
    def score(self) -> float:
        """
        Gesamtscore 0–100, robust gegen graue / segmentierte Bilder.
        """
        # Basis-Metriken (0–1)
        res_score = min(self.pixels / 20_000_000, 1.0) if self.pixels > 0 else 0.0
        size_score = min(self.size_bytes / 8_000_000, 1.0) if self.size_bytes > 0 else 0.0
        jpg_q = min(self.quality_score / 40_000_000, 1.0) if self.quality_score > 0 else 0.0

        # Effektiver Detailgrad (bereits um flat_fraction bereinigt)
        detail = max(0.0, min(self.detail, 1.0))

        s = (
            0.20 * res_score +
            0.20 * size_score +
            0.10 * jpg_q +
            0.50 * detail
        )

        # harte Strafen
        if self.flat_fraction > 0.5:
            # sehr viel graue/konstante Fläche → stark abwerten
            s *= 0.2

        if self.segment_suspect:
            s *= 0.2

        if self.load_failed:
            s = 0.0

        return s * 100.0


# Ergebnis-Datamodelle für die Desktop-App
@dataclass
class UiImageResult:
    info: PhotoInfo
    is_best: bool
    is_broken: bool
    thumb_path: str


@dataclass
class UiGroupResult:
    key: str
    images: List[UiImageResult]


@dataclass
class AnalysisResult:
    directory: str
    groups: List[UiGroupResult]
    thumb_dir: str
    heatmap_dir: str = ""


# ---------------------------------------------------------
# Logging
# ---------------------------------------------------------
class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "level": record.levelname,
            "message": record.getMessage(),
        }
        return json.dumps(data, ensure_ascii=False)


def setup_logging(logfile: str, verbose: bool) -> logging.Logger:
    logger = logging.getLogger("deduplicate")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fh = logging.FileHandler(logfile, encoding="utf-8")
    fh.setFormatter(JsonFormatter())
    logger.addHandler(fh)

    ch = logging.StreamHandler()
    ch.setFormatter(logging.Formatter("%(message)s"))
    ch.setLevel(logging.INFO if verbose else logging.WARNING)
    logger.addHandler(ch)

    return logger


def log(msg: str):
    if LOGGER:
        LOGGER.info(msg)
    else:
        print(msg)


def compute_file_hash(path: str, chunk_size: int = 8192) -> str:
    """
    Sha256-Hash für exakte Duplikat-Erkennung (gleiche Größe + Inhalt).
    """
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------
# JPEG-Qualitätsheuristik
# ---------------------------------------------------------
def estimate_quality_score(img: Image.Image) -> float:
    """
    Grobe Heuristik:
    - Basis: Anzahl Pixel
    - Modifikation: JPEG-Quantisierungstabelle (falls vorhanden)
    """
    w, h = img.size
    base = w * h

    qtables = getattr(img, "quantization", None)
    if isinstance(qtables, dict) and qtables:
        total = sum(sum(t) for t in qtables.values())
        count = sum(len(t) for t in qtables.values())
        if count:
            avg_q = total / count
            return base * (1.0 / max(avg_q, 1.0))

    return float(base)


# ---------------------------------------------------------
# Detail / Flatness / Heatmap
# ---------------------------------------------------------
def compute_detail_features(gray: np.ndarray):
    """
    Berechnet:
    - detail_raw: 0–1 basierend auf Laplace-Varianz (Kanten)
    - flat_fraction: Anteil "flacher" Zeilen (low std)
    - gray_std: globale Std
    - detail_effective: detail_raw * (1 - flat_fraction)^2 (mit Grauflächenstrafe)
    - heatmap: 8-bit Darstellung der Kantenstärke
    """
    if gray.size == 0:
        z = np.zeros_like(gray, dtype=np.uint8)
        return 0.0, 0.0, 0.0, 0.0, z

    g = gray.astype(np.float32)

    # Laplace 3x3 (ohne skimage, robust)
    k = np.array([
        [0,  1, 0],
        [1, -4, 1],
        [0,  1, 0]
    ], dtype=np.float32)

    lap = (
        g[:-2, 1:-1] * k[0, 1] +
        g[1:-1, :-2] * k[1, 0] +
        g[1:-1, 1:-1] * k[1, 1] +
        g[1:-1, 2:] * k[1, 2] +
        g[2:, 1:-1] * k[2, 1]
    )

    lap_var = float(lap.var())
    # 300 ist erfahrungsgemäß "sehr detailreich"
    detail_raw = max(0.0, min(lap_var / 300.0, 1.0))

    # Zeilen-Flachheit
    row_std = g.std(axis=1)
    flat_fraction = float((row_std < 5.0).mean())  # Anteil sehr flacher Zeilen

    # globale Std
    gray_std = float(g.std())

    # harte Strafe für fast komplett graue Bilder
    if gray_std < 5.0:
        detail_raw = 0.0

    # Effektiver Detailgrad: graue Bereiche ziehen die Wertung massiv runter
    detail_effective = detail_raw * (1.0 - flat_fraction) ** 2

    # Heatmap bauen
    heatmap = np.zeros_like(gray, dtype=np.uint8)
    if lap.size > 0:
        hm = np.clip(np.abs(lap) * 4.0, 0, 255).astype(np.uint8)
        heatmap[1:-1, 1:-1] = hm

    return detail_effective, detail_raw, flat_fraction, gray_std, heatmap


# ---------------------------------------------------------
# Segmentfehler
# ---------------------------------------------------------
def has_segment_error(gray: np.ndarray) -> bool:
    if gray.size == 0 or gray.shape[0] < 4:
        return False

    edges = sobel(gray.astype(np.float32))
    row_means = gray.mean(axis=1)
    edge_means = edges.mean(axis=1)

    diffs = np.abs(np.diff(row_means)) + CFG.edge_weight * np.abs(np.diff(edge_means))
    median = np.median(diffs)
    mad = np.median(np.abs(diffs - median)) or 1e-6
    T = median + CFG.segment_sigma * mad
    hits = (diffs > T).sum()
    return hits >= max(4, int(0.1 * diffs.size))


# ---------------------------------------------------------
# EXIF / Dateiname Zeitstempel
# ---------------------------------------------------------
def parse_exif_datetime(img: Image.Image) -> Optional[datetime]:
    try:
        exif = img.getexif()
        if not exif:
            return None
        for tag in (36867, 36868, 306):
            val = exif.get(tag)
            if not val:
                continue
            if isinstance(val, bytes):
                val = val.decode(errors="ignore")
            val = str(val).strip()
            for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    return datetime.strptime(val, fmt)
                except Exception:
                    continue
    except Exception:
        return None
    return None


def parse_filename_datetime(name: str) -> Optional[datetime]:
    stem, _ = os.path.splitext(os.path.basename(name))
    for sep in ("_", "-"):
        parts = stem.split(sep)
        if len(parts) < 2:
            continue
        if len(parts[0]) == 8 and parts[0].isdigit() and parts[1][:6].isdigit():
            try:
                return datetime.strptime(parts[0] + parts[1][:6], "%Y%m%d%H%M%S")
            except Exception:
                continue
    return None


# ---------------------------------------------------------
# Gruppierung & Auswahl
# ---------------------------------------------------------
def group_by_time(infos: List[PhotoInfo]) -> Dict[str, List[PhotoInfo]]:
    groups: Dict[str, List[PhotoInfo]] = {}
    for info in infos:
        groups.setdefault(info.time_key, []).append(info)
    return groups


def pick_best(infos: List[PhotoInfo]) -> Tuple[PhotoInfo, List[PhotoInfo]]:
    """
    Wählt bestes Bild innerhalb einer Zeitgruppe.
    Graue/segmentierte/fehlerhafte Bilder verlieren gegen "gesunde".
    """

    # Kandidaten filtern
    valid = [i for i in infos if not i.load_failed]
    if not valid:
        best = max(infos, key=lambda i: (i.score, i.pixels, i.size_bytes))
        broken = [i for i in infos if i.filename != best.filename]
        return best, broken

    # Score wird auf 3 Nachkommastellen geclustert, damit "identisches Scoring"
    # nicht an FP-Rauschen scheitert. Bei gleichem Score gewinnt das größere Bild.
    def score_bucket(info: PhotoInfo) -> float:
        return round(info.score, 3)

    max_score = max(score_bucket(i) for i in valid)
    best_candidates = [i for i in valid if score_bucket(i) == max_score]

    # Score ist bereits durch flat_fraction und segment_suspect abgewertet,
    # daher reicht eine leichte Priorisierung für "gesunde" Bilder aus. Bei
    # identischem Score wird zuerst nach Auflösung/Dateigröße, dann nach
    # Inhaltshash entschieden, um stabile Duplikat-Entscheidungen zu treffen.
    best = max(
        best_candidates,
        key=lambda i: (
            score_bucket(i),          # Hauptkriterium (gerundet)
            i.pixels,                 # größeres Bild bevorzugen
            i.size_bytes,             # falls gleiche Auflösung
            i.file_hash,              # exakte Duplikate deterministisch behandeln
            not i.segment_suspect,    # nur als Tie-Breaker
            -i.flat_fraction,
            i.detail,
            i.filename,               # letzter stabiler Tie-Breaker
        ),
    )
    broken = [i for i in infos if i.filename != best.filename]
    return best, broken


# ---------------------------------------------------------
# Datei-Inspektion
# ---------------------------------------------------------
def inspect_file(args) -> PhotoInfo:
    directory, fname, heatmap_dir = args
    path = os.path.join(directory, fname)

    heatmap_dir = heatmap_dir or directory
    os.makedirs(heatmap_dir, exist_ok=True)
    heatmap_path = os.path.join(heatmap_dir, f"{fname}.heatmap.jpg")

    try:
        img = Image.open(path)
        img = ImageOps.exif_transpose(img)
        w, h = img.size

        dt = parse_exif_datetime(img) if CFG.prefer_exif_time else None
        if dt is None:
            dt = parse_filename_datetime(fname)
        time_key = dt.strftime("%Y%m%d_%H%M%S") if dt else os.path.splitext(fname)[0]

        qs = estimate_quality_score(img)

        # Thumbnail für Analysen
        if max(w, h) > CFG.max_dim:
            img.thumbnail((CFG.max_dim, CFG.max_dim), Image.LANCZOS)
        gray = np.array(img.convert("L"))

        seg = has_segment_error(gray)
        detail_effective, detail_raw, flat_fraction, gray_std, heatmap = compute_detail_features(gray)

        # Heatmap speichern (daneben im gleichen Ordner)
        try:
            Image.fromarray(heatmap).save(heatmap_path, quality=80)
        except Exception:
            heatmap_path = ""

        size = os.path.getsize(path)
        try:
            file_hash = compute_file_hash(path)
        except Exception:
            file_hash = ""

        return PhotoInfo(
            filename=fname,
            path=path,
            time_key=time_key,
            size_bytes=size,
            width=w,
            height=h,
            quality_score=qs,
            segment_suspect=seg,
            load_failed=False,
            detail=detail_effective,
            detail_raw=detail_raw,
            flat_fraction=flat_fraction,
            gray_std=gray_std,
            heatmap_path=heatmap_path,
            file_hash=file_hash,
        )

    except Exception as e:
        return PhotoInfo(
            filename=fname,
            path=path,
            time_key=os.path.splitext(fname)[0],
            size_bytes=0,
            width=0,
            height=0,
            quality_score=0.0,
            segment_suspect=True,
            load_failed=True,
            detail=0.0,
            detail_raw=0.0,
            flat_fraction=1.0,
            gray_std=0.0,
            heatmap_path="",
            note=str(e),
        )


# ---------------------------------------------------------
# UI-taugliche Analyse (ohne Verschieben/Löschen)
# ---------------------------------------------------------
def analyze_directory(directory: str, thumb_dir: Optional[str] = None, max_dim: Optional[int] = None,
                      workers: Optional[int] = None) -> AnalysisResult:
    """
    Führt die gleiche Analyse wie process_directory durch, bewegt aber keine Dateien.
    Gibt gruppierte Ergebnisse und erzeugte Pfade (Thumbnails/Heatmaps) zurück.
    """
    directory = os.path.abspath(directory.rstrip("/"))
    if max_dim is not None:
        CFG.max_dim = max_dim
    if workers is not None:
        CFG.workers = max(1, workers)

    files = [
        f for f in sorted(os.listdir(directory))
        if f.lower().endswith(".jpg") and os.path.isfile(os.path.join(directory, f))
    ]
    infos: List[PhotoInfo] = []
    heatmap_dir = os.path.abspath(os.path.join(directory, ".deduplicate_heatmaps"))
    if files:
        os.makedirs(heatmap_dir, exist_ok=True)
        with ProcessPoolExecutor(max_workers=CFG.workers) as exe:
            futures = {exe.submit(inspect_file, (directory, f, heatmap_dir)): f for f in files}
            for fut in as_completed(futures):
                try:
                    infos.append(fut.result())
                except Exception as e:
                    log(f"[ERROR] Metadaten: {e}")
    else:
        return AnalysisResult(directory=directory, groups=[], thumb_dir=thumb_dir or "", heatmap_dir=heatmap_dir)

    groups = group_by_time(infos)
    thumb_dir = thumb_dir or os.path.join(directory, ".deduplicate_thumbs")
    os.makedirs(thumb_dir, exist_ok=True)

    result_groups: List[UiGroupResult] = []
    for key, g_infos in sorted(groups.items()):
        entries: List[UiImageResult] = []

        if len(g_infos) == 1:
            info = g_infos[0]
            best_name = info.filename
            is_broken_default = info.segment_suspect or (info.flat_fraction > 0.6) or info.load_failed
        else:
            best, _ = pick_best(g_infos)
            best_name = best.filename
            is_broken_default = False

        for info in g_infos:
            base_name, _ = os.path.splitext(info.filename)
            thumb_name = f"{key}_{base_name}.jpg"
            thumb_path = os.path.join(thumb_dir, thumb_name)
            if not os.path.exists(thumb_path):
                make_thumbnail(info.path, thumb_path)

            is_best = info.filename == best_name
            is_broken = (info.filename != best_name) or is_broken_default or info.segment_suspect or info.load_failed

            entries.append(
                UiImageResult(
                    info=info,
                    is_best=is_best,
                    is_broken=is_broken,
                    thumb_path=thumb_path,
                )
            )

        result_groups.append(UiGroupResult(key=key, images=entries))

    return AnalysisResult(directory=directory, groups=result_groups, thumb_dir=thumb_dir, heatmap_dir=heatmap_dir)


# ---------------------------------------------------------
# Verzeichnis-Verarbeitung
# ---------------------------------------------------------
def process_directory(directory: str):
    directory = directory.rstrip("/")

    broken_dir = os.path.join(directory, "broken")
    single_dir = os.path.join(directory, "single")
    heatmap_dir = os.path.abspath(os.path.join(directory, ".deduplicate_heatmaps"))
    os.makedirs(broken_dir, exist_ok=True)
    os.makedirs(single_dir, exist_ok=True)
    os.makedirs(heatmap_dir, exist_ok=True)

    log(f"=== Verarbeite: {directory} ===")

    files = [
        f for f in sorted(os.listdir(directory))
        if f.lower().endswith(".jpg") and os.path.isfile(os.path.join(directory, f))
    ]
    if not files:
        log("Keine JPG-Dateien gefunden.")
        return

    infos: List[PhotoInfo] = []
    with ProcessPoolExecutor(max_workers=CFG.workers) as exe:
        futures = {exe.submit(inspect_file, (directory, f, heatmap_dir)): f for f in files}
        for fut in as_completed(futures):
            try:
                infos.append(fut.result())
            except Exception as e:
                log(f"[ERROR] Metadaten: {e}")

    groups = group_by_time(infos)
    html_groups: Dict[str, List[HtmlImageEntry]] = {}

    for key, g_infos in groups.items():
        entries: List[HtmlImageEntry] = []

        if len(g_infos) == 1:
            info = g_infos[0]
            if info.load_failed:
                dst = os.path.join(broken_dir, info.filename)
                final_path = dst if not CFG.dry_run else info.path
                if not CFG.dry_run and os.path.exists(info.path):
                    shutil.move(info.path, dst)
                is_best = False
                is_broken = True
                log(f"[BROKEN] {info.filename} (Load-Fehler)")
            else:
                dst = os.path.join(single_dir, info.filename)
                final_path = dst if not CFG.dry_run else info.path
                if not CFG.dry_run and os.path.exists(info.path):
                    shutil.move(info.path, dst)
                is_best = True
                is_broken = info.segment_suspect or (info.flat_fraction > 0.6)
                log(f"[SINGLE] {info.filename} (score={info.score:.1f})")

            entries.append(_make_html_entry(info, final_path, is_best, is_broken))
            html_groups[key] = entries
            continue

        # mehrere Bilder
        best, broken = pick_best(g_infos)
        log(f"[GRUPPE {key}] best={best.filename} score={best.score:.1f}, flat={best.flat_fraction:.2f}")

        for info in g_infos:
            if info.filename == best.filename:
                final_path = info.path
                is_best = True
                is_broken = False
            else:
                dst = os.path.join(broken_dir, info.filename)
                final_path = dst if not CFG.dry_run else info.path
                if not CFG.dry_run and os.path.exists(info.path):
                    shutil.move(info.path, dst)
                is_best = False
                is_broken = True
                log(f"[BROKEN/DUP] {info.filename} (score={info.score:.1f}, flat={info.flat_fraction:.2f})")

            entries.append(_make_html_entry(info, final_path, is_best, is_broken))

        html_groups[key] = entries

    report_path = os.path.join(directory, "report.html")
    thumb_dir = os.path.join(directory, "thumbs")
    write_html_report(html_groups, report_path, thumb_dir)
    log(f"HTML-Report erstellt: {report_path}")


def _make_html_entry(info: PhotoInfo, final_path: str, is_best: bool, is_broken: bool) -> HtmlImageEntry:
    return HtmlImageEntry(
        filename=info.filename,
        path=final_path,
        score=info.score,
        is_best=is_best,
        is_broken=is_broken,

        res_score=min(info.pixels / 20_000_000, 1.0) if info.pixels > 0 else 0.0,
        size_score=min(info.size_bytes / 8_000_000, 1.0) if info.size_bytes > 0 else 0.0,
        jpg_q=min(info.quality_score / 40_000_000, 1.0) if info.quality_score > 0 else 0.0,

        detail=info.detail,
        detail_raw=info.detail_raw,
        flat_fraction=info.flat_fraction,
        gray_std=info.gray_std,

        width=info.width,
        height=info.height,
        size_bytes=info.size_bytes,

        segment_suspect=info.segment_suspect,
        load_failed=info.load_failed,
        exif_time=info.time_key,
        heatmap_path=info.heatmap_path,
    )


# ---------------------------------------------------------
# CLI / MAIN
# ---------------------------------------------------------
def parse_args():
    import argparse
    p = argparse.ArgumentParser(
        description="Dedupliziert JPGs nach Zeitstempel & Qualitätsheuristik."
    )
    p.add_argument("dirs", nargs="+", help="Zu verarbeitende Verzeichnisse")
    p.add_argument("--max-dim", type=int, default=CFG.max_dim)
    p.add_argument("--workers", type=int, default=CFG.workers)
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-exif-time", action="store_true")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()

    CFG.max_dim = args.max_dim
    CFG.workers = max(1, args.workers)
    CFG.verbose = not args.quiet
    CFG.dry_run = args.dry_run
    CFG.prefer_exif_time = not args.no_exif_time

    open(LOGFILE, "w").close()
    LOGGER = setup_logging(LOGFILE, CFG.verbose)

    log(f"Starte mit Config: {CFG}")

    for d in args.dirs:
        if os.path.isdir(d):
            process_directory(d)
        else:
            log(f"Überspringe {d}: kein Verzeichnis.")

    log("FERTIG ✓")
