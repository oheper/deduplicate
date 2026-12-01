#!/usr/bin/env python3
"""
Schlanke Web-UI (Flask) für die Deduplizierung.
- Verzeichnisauswahl und Analyse
- Vorschau-Thumbnails (lazy geladen vom Filesystem)
- Auswahl der zu behaltenden Bilder, Bereinigung (verschieben nach _discard oder löschen)
"""

import os
import shutil
import base64
import threading
from typing import List, Set
import logging

from flask import (
    Flask, request, redirect, url_for, send_file, render_template_string, flash
)

from clean_images import analyze_directory, AnalysisResult, UiImageResult

app = Flask(__name__)
app.secret_key = "deduplicate-secret"  # nur für Flash-Messages
app.jinja_env.filters["b64p"] = lambda s: base64.urlsafe_b64encode(str(s).encode("utf-8")).decode("ascii")

# Logging für Debug des Move/Delete-Flows
logging.basicConfig(
    filename="web_app.log",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

# Zustand im Speicher (Single-User)
current_result: AnalysisResult | None = None
batch_base_dir: str | None = None
batch_dirs: List[str] = []
batch_prepared: dict[str, AnalysisResult] = {}
batch_order: List[str] = []
batch_lock = threading.Lock()
batch_thread: threading.Thread | None = None
current_batch_index: int = -1

BASE_TEMPLATE = """
<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="UTF-8">
  <title>DeDuplicate – Web UI</title>
  <style>
    body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin: 0; background: #f5f7fb; color: #111; }
    header { background: #0d6efd; color: white; padding: 14px 20px; }
    main { padding: 16px 20px 60px; max-width: 1400px; margin: 0 auto; }
    h1 { margin: 0; font-size: 20px; }
    form.inline { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top: 10px;}
    input[type=text]{padding:8px; min-width:320px;}
    button { padding:9px 12px; border:0; border-radius:8px; cursor:pointer; background:#0d6efd; color:white; }
    button.secondary { background:#6c757d; }
    button.danger { background:#dc3545; }
    .msg { margin:10px 0; padding:10px 12px; border-radius:8px; background:#e7f3ff; color:#084298; }
    .grid { display:grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap:12px; margin-top:12px; }
    .card { background:white; border-radius:12px; padding:10px; box-shadow:0 4px 10px rgba(0,0,0,0.06); display:flex; flex-direction:column; gap:6px; min-height:220px; }
    .thumb { width:100%; aspect-ratio:4/3; object-fit:cover; border-radius:8px; background:#eceff4; }
    .bad { border:2px solid #dc3545; }
    .best { border:2px solid #198754; }
    .meta { font-size:12px; color:#333; line-height:1.35; }
    .controls { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:10px; }
    .pill { font-size:12px; color:#444; }
    .group-title { font-weight:700; font-size:15px; margin:0; }
    .section { margin-top:16px; }
    .group-block { margin-top:18px; padding-top:12px; border-top:1px solid #dce3ed; }
    label.cb { font-weight:600; display:inline-block; margin-top:4px; }
    .split { display:flex; gap:14px; align-items:flex-start; }
    .col { flex:1; min-width:280px; }
    .col h4 { margin:4px 0; font-size:13px; color:#444; }
    .slider-row { display:flex; align-items:center; gap:10px; margin-top:6px; flex-wrap:wrap; }
    .slider-row input[type=range]{ width:220px; }
    .card .controls a { font-size:12px; }
    .small-btn { padding:6px 8px; font-size:12px; }
    /* Overlay */
    .overlay { position:fixed; inset:0; background:rgba(0,0,0,0.7); display:flex; align-items:center; justify-content:center; padding:20px; z-index:999; }
    .overlay.hidden { display:none; }
    .overlay-inner { background:#0b1624; color:white; border-radius:12px; padding:12px; max-width:90vw; max-height:90vh; box-shadow:0 12px 30px rgba(0,0,0,0.4); display:flex; flex-direction:column; gap:10px; }
    .overlay-bar { display:flex; align-items:center; gap:10px; flex-wrap:wrap; font-size:13px; }
    .overlay-img-wrap { display:flex; justify-content:center; align-items:center; background:#0b1624; }
    .overlay-img { max-width:88vw; max-height:78vh; border-radius:10px; box-shadow:0 6px 16px rgba(0,0,0,0.35); }
    .badge { padding:4px 8px; border-radius:999px; background:#198754; color:white; font-size:12px; }
    .badge.trash { background:#dc3545; }
    .hint { color:#bcd; font-size:12px; }
  </style>
</head>
<body>
  <header>
    <h1>DeDuplicate – Web UI</h1>
    <form class="inline" method="post" action="{{ url_for('analyze') }}">
      <label>Verzeichnis:
        <input type="text" name="directory" value="{{ current_dir }}" placeholder="/pfad/zum/ordner">
      </label>
      <button type="submit">Analyse starten</button>
    </form>
    <form class="inline" method="post" action="{{ url_for('batch') }}">
      <label>Batch-Basis:
        <input type="text" name="batch_directory" value="{{ batch_info.base_dir or '' }}" placeholder="/pfad/mit/unterordnern">
      </label>
      <button type="submit" class="secondary">Batch starten</button>
      {% if batch_info.total %}
        <span class="pill">{{ batch_info.prepared }}/{{ batch_info.total }} vorbereitet</span>
        <span class="pill">Wartend: {{ batch_info.remaining }}</span>
      {% endif %}
    </form>
    {% if batch_info.prepared %}
      <div class="controls">
        <form class="inline" method="post" action="{{ url_for('prev_dir') }}">
          <button type="submit" class="secondary small-btn">◀ Vorheriger Ordner</button>
        </form>
        <form class="inline" method="post" action="{{ url_for('next_dir') }}">
          <button type="submit" class="secondary small-btn">Nächster Ordner ▶</button>
        </form>
        <span class="pill">Aktuell {{ batch_info.current_pos }}/{{ batch_info.prepared }}</span>
        {% if batch_info.remaining %}
          <span class="pill">{{ batch_info.remaining }} Ordner werden noch vorbereitet …</span>
        {% endif %}
      </div>
    {% endif %}
    {% if result %}
      <div class="controls">
        <button type="button" class="secondary" onclick="selectAll(true)">Alle behalten</button>
        <button type="button" class="secondary" onclick="selectAll(false)">Alle entfernen</button>
        <button type="button" class="secondary" onclick="selectBest()">Nur beste behalten</button>
        <span class="pill">{{ total_images }} Bilder in {{ total_groups }} Gruppen</span>
        <span class="pill">Bereinigen-Button unten im Ergebnis-Formular verwenden</span>
      </div>
    {% endif %}
  </header>
  <main>
    {% with messages = get_flashed_messages() %}
      {% if messages %}
        {% for m in messages %}<div class="msg">{{ m }}</div>{% endfor %}
      {% endif %}
    {% endwith %}

    {% if result %}
      <form method="post" action="{{ url_for('cleanup') }}">
        <input type="hidden" name="directory" value="{{ result.directory }}">
        <div class="controls">
          <button type="submit" class="danger">Bereinigen</button>
          <select name="mode">
            <option value="discard">Nach _discard verschieben</option>
            <option value="delete">Endgültig löschen</option>
          </select>
        </div>
        {% for group in result.groups %}
          <div class="group-block" data-group="{{ group.key }}">
            <div class="group-title">{{ group.key }} &ndash; {{ group.images|length }} Bild(er)</div>
            {% set scores = group.images|map(attribute='info.score')|list %}
            {% set min_score = scores|min %}
            {% set max_score = scores|max %}
            {% set start_score = max_score %}
            <div class="slider-row">
              <label>Score-Schwelle:</label>
              <input type="range" min="{{ '%.1f'|format(min_score) }}" max="{{ '%.1f'|format(max_score) }}" value="{{ '%.1f'|format(start_score) }}" step="0.1" data-group="{{ group.key }}" class="score-slider">
              <span class="pill" id="label-{{ group.key }}">{{ '%.1f'|format(start_score) }}</span>
              <button type="button" class="secondary small-btn" onclick="applySlider('{{ group.key }}')">Filter anwenden</button>
            </div>
            <div class="split" data-group="{{ group.key }}">
              <div class="col keep-col">
                <h4>Behalten</h4>
                <div class="grid">
                {% for img in group.images %}
              <div class="card" data-group="{{ group.key }}" data-score="{{ "%.1f"|format(img.info.score) }}" data-path="{{ img.info.path }}"
                   data-pixels="{{ img.info.width * img.info.height }}" data-size="{{ img.info.size_bytes }}"
                   data-hash="{{ img.info.file_hash }}" data-full="{{ url_for('serve_file') }}?p={{ img.info.path|b64p }}"
                   data-name="{{ img.info.filename }}">
                    <img loading="lazy" class="thumb {% if img.is_best %}best{% elif img.is_broken %}bad{% endif %}"
                         src="{{ url_for('serve_file') }}?p={{ img.thumb_path|b64p }}" onclick="openOverlay(this.closest('.card'))">
                    <label class="cb"><input type="checkbox" name="keep" value="{{ img.info.path|b64p }}" {% if img.is_best and not img.is_broken %}checked{% endif %}> Behalten</label>
                    <div class="meta">
                      {{ img.info.filename }}<br>
                      Score {{ "%.1f"|format(img.info.score) }} | flat {{ "%.2f"|format(img.info.flat_fraction) }}<br>
                      {{ img.info.width }}×{{ img.info.height }} – {{ img.info.size_bytes }} bytes<br>
                      seg={{ img.info.segment_suspect }} load={{ img.info.load_failed }}<br>
                      Zeit: {{ img.info.time_key }}
                    </div>
                    <div class="controls">
                      <a href="{{ url_for('serve_file') }}?p={{ img.info.path|b64p }}" target="_blank">Original</a>
                      {% if img.info.heatmap_path %}
                        <a href="{{ url_for('serve_file') }}?p={{ img.info.heatmap_path|b64p }}" target="_blank">Heatmap</a>
                      {% endif %}
                      <button type="button" class="secondary small-btn" onclick="moveCard(this, 'trash')">→ Trash</button>
                      <button type="button" class="secondary small-btn" onclick="moveCard(this, 'keep')">← Keep</button>
                    </div>
                  </div>
                {% endfor %}
                </div>
              </div>
              <div class="col trash-col">
                <h4>Trash</h4>
                <div class="grid"></div>
              </div>
            </div>
          </div>
        {% endfor %}
      </form>
    {% else %}
      {% if batch_info.total %}
        <p>Batch läuft für {{ batch_info.base_dir }}. Erste Ergebnisse erscheinen, sobald sie vorbereitet sind.</p>
      {% else %}
        <p>Verzeichnis wählen und Analyse starten. Ergebnisse erscheinen hier.</p>
      {% endif %}
    {% endif %}
  </main>
  <div id="overlay" class="overlay hidden">
    <div class="overlay-inner">
      <div class="overlay-bar">
        <strong id="ov-title"></strong>
        <span id="ov-meta"></span>
        <span id="ov-keep" class="badge">Keep</span>
        <span class="hint">Pfeil links/rechts: Bild · Pfeil hoch/runter: Zeitgruppe · Space: Keep/Trash · Klick außen: schließen</span>
        <button type="button" class="secondary small-btn" onclick="closeOverlay()">Schließen</button>
      </div>
      <div class="overlay-img-wrap">
        <img id="ov-img" class="overlay-img" src="" alt="">
      </div>
    </div>
  </div>
  <script>
    function applySlider(groupKey) {
      const slider = document.querySelector(`.score-slider[data-group='${groupKey}']`);
      const threshold = parseFloat(slider.value || 0);
      document.getElementById(`label-${groupKey}`).textContent = threshold;
      const block = document.querySelector(`.split[data-group='${groupKey}']`);
      if (!block) return;
      const keepGrid = block.querySelector('.keep-col .grid');
      const trashGrid = block.querySelector('.trash-col .grid');
      const cards = Array.from(block.querySelectorAll('.card'));
      const keepSet = new Set();
      const byScore = new Map();

      cards.forEach(card => {
        const score = parseFloat(card.dataset.score || "0");
        if (score >= threshold) {
          const key = card.dataset.score || score.toFixed(1);
          if (!byScore.has(key)) byScore.set(key, []);
          byScore.get(key).push(card);
        }
      });

      byScore.forEach(list => {
        if (!list.length) return;
        list.sort((a, b) => {
          const pa = parseInt(a.dataset.pixels || "0", 10);
          const pb = parseInt(b.dataset.pixels || "0", 10);
          if (pa !== pb) return pb - pa;
          const sa = parseInt(a.dataset.size || "0", 10);
          const sb = parseInt(b.dataset.size || "0", 10);
          return sb - sa;
        });
        const maxPixels = parseInt(list[0].dataset.pixels || "0", 10);
        const topPixelCards = list.filter(card => parseInt(card.dataset.pixels || "0", 10) === maxPixels);
        const maxSize = topPixelCards.reduce(
          (m, card) => Math.max(m, parseInt(card.dataset.size || "0", 10)), 0
        );
        const seenHashes = new Set();
        list.forEach(card => {
          const pixels = parseInt(card.dataset.pixels || "0", 10);
          const size = parseInt(card.dataset.size || "0", 10);
          const hash = (card.dataset.hash || "").trim();
          const isTopResolution = pixels === maxPixels && size === maxSize;
          if (isTopResolution) {
            if (hash && seenHashes.has(hash)) {
            } else {
              keepSet.add(card);
              if (hash) seenHashes.add(hash);
            }
          }
        });
      });

      cards.forEach(card => {
        const keep = keepSet.has(card);
        const checkbox = card.querySelector("input[type=checkbox]");
        if (checkbox) checkbox.checked = keep;
        if (keep) {
          keepGrid.appendChild(card);
        } else {
          trashGrid.appendChild(card);
        }
      });
    }

    function moveCard(btn, target) {
      const card = btn.closest('.card');
      const block = card.closest('.split');
      if (!card || !block) return;
      const keepGrid = block.querySelector('.keep-col .grid');
      const trashGrid = block.querySelector('.trash-col .grid');
      const checkbox = card.querySelector("input[type=checkbox]");
      if (target === 'trash') {
        if (checkbox) checkbox.checked = false;
        trashGrid.appendChild(card);
      } else {
        if (checkbox) checkbox.checked = true;
        keepGrid.appendChild(card);
      }
    }

    function selectAll(state) {
      document.querySelectorAll('input[type=checkbox][name=keep]').forEach(cb => cb.checked = state);
    }
    function selectBest() {
      document.querySelectorAll('.card').forEach(card => {
        const best = card.querySelector('.best') !== null;
        const cb = card.querySelector('input[type=checkbox][name=keep]');
        if (cb) cb.checked = best;
      });
    }

    // Initial Filter pro Gruppe basierend auf Slider-Startwert
    document.addEventListener('DOMContentLoaded', () => {
      document.querySelectorAll('.score-slider').forEach(slider => {
        applySlider(slider.dataset.group);
        slider.addEventListener('input', () => applySlider(slider.dataset.group));
      });
    });

    // Overlay-Viewer ---------------------------------------------------------
    const overlayEl = document.getElementById('overlay');
    const ovImg = document.getElementById('ov-img');
    const ovTitle = document.getElementById('ov-title');
    const ovMeta = document.getElementById('ov-meta');
    const ovKeep = document.getElementById('ov-keep');

    function getGroupCards(groupKey) {
      const block = document.querySelector(`.group-block[data-group='${groupKey}']`);
      if (!block) return [];
      return Array.from(block.querySelectorAll('.card'));
    }

    function showCard(groupKey, index) {
      const cards = getGroupCards(groupKey);
      if (!cards.length) return false;
      const targetIndex = Math.min(Math.max(index, 0), cards.length - 1);
      const card = cards[targetIndex];
      if (!card) return false;
      overlayEl.dataset.group = groupKey;
      overlayEl.dataset.index = targetIndex;
      renderOverlay(card, targetIndex + 1, cards.length);
      return true;
    }

    function renderOverlay(card, pos, total) {
      const full = card.dataset.full || card.querySelector('.thumb')?.src;
      ovImg.src = full || '';
      const groupKey = card.dataset.group || '';
      const name = card.dataset.name || card.dataset.path || '';
      ovTitle.textContent = `${groupKey} – ${name}`;
      ovMeta.textContent = `${pos}/${total}`;
      const cb = card.querySelector("input[name=keep]");
      const isKeep = cb && cb.checked;
      ovKeep.textContent = isKeep ? 'Keep' : 'Trash';
      ovKeep.classList.toggle('trash', !isKeep);
    }

    function openOverlay(card) {
      if (!card) return;
      const groupKey = card.dataset.group;
      if (!groupKey) return;
      const cards = getGroupCards(groupKey);
      const index = cards.indexOf(card);
      overlayEl.classList.remove('hidden');
      overlayEl.dataset.group = groupKey;
      overlayEl.dataset.index = index >= 0 ? index : 0;
      renderOverlay(card, (index >= 0 ? index : 0) + 1, cards.length || 1);
    }

    function closeOverlay() {
      overlayEl.classList.add('hidden');
      ovImg.src = '';
    }

    overlayEl.addEventListener('click', (e) => {
      if (e.target === overlayEl) {
        closeOverlay();
      }
    });

    function setKeepState(card, keep) {
      const cb = card.querySelector("input[name=keep]");
      if (cb) cb.checked = keep;
      const block = card.closest('.split');
      if (block) {
        const keepGrid = block.querySelector('.keep-col .grid');
        const trashGrid = block.querySelector('.trash-col .grid');
        if (keep) {
          keepGrid.appendChild(card);
        } else {
          trashGrid.appendChild(card);
        }
      }
    }

    function toggleKeep(card) {
      const cb = card.querySelector("input[name=keep]");
      const keep = !(cb && cb.checked);
      setKeepState(card, keep);
      const groupKey = card.dataset.group;
      const cards = getGroupCards(groupKey);
      const idx = cards.indexOf(card);
      renderOverlay(card, idx + 1, cards.length || 1);
    }

    function currentOverlayCard() {
      const groupKey = overlayEl.dataset.group;
      const idx = parseInt(overlayEl.dataset.index || "0", 10);
      const cards = getGroupCards(groupKey);
      return cards[idx] || null;
    }

    document.addEventListener('keydown', (e) => {
      if (overlayEl.classList.contains('hidden')) return;
      const groupKey = overlayEl.dataset.group;
      const idx = parseInt(overlayEl.dataset.index || "0", 10);
      const cards = getGroupCards(groupKey);
      if (!cards.length) return;
      if (['ArrowLeft','ArrowRight','ArrowUp','ArrowDown',' '].includes(e.key)) {
        e.preventDefault();
      }
      if (e.key === 'ArrowLeft') {
        const prev = Math.max(idx - 1, 0);
        showCard(groupKey, prev);
      } else if (e.key === 'ArrowRight') {
        const next = Math.min(idx + 1, cards.length - 1);
        showCard(groupKey, next);
      } else if (e.key === ' ') {
        const card = cards[idx];
        if (card) toggleKeep(card);
      } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        const groups = Array.from(document.querySelectorAll('.group-block')).map(el => el.dataset.group);
        const gIdx = groups.indexOf(groupKey);
        if (gIdx >= 0) {
          const nextGroup = e.key === 'ArrowDown' ? groups[gIdx + 1] : groups[gIdx - 1];
          if (nextGroup) {
            showCard(nextGroup, 0);
          }
        }
      } else if (e.key === 'Escape') {
        closeOverlay();
      }
    });
  </script>
</body>
</html>
"""


def contains_jpegs(directory: str) -> bool:
    try:
        for name in os.listdir(directory):
            if name.lower().endswith(".jpg") and os.path.isfile(os.path.join(directory, name)):
                return True
    except Exception:
        return False
    return False


def list_candidate_dirs(base_dir: str) -> List[str]:
    """
    Liefert Basisordner + Unterordner (Tiefe 1), die JPGs enthalten.
    """
    base_dir = os.path.abspath(base_dir.rstrip("/"))
    if not os.path.isdir(base_dir):
        return []

    candidates: List[str] = []
    if contains_jpegs(base_dir):
        candidates.append(base_dir)

    try:
        subdirs = [
            os.path.join(base_dir, d)
            for d in sorted(os.listdir(base_dir))
            if os.path.isdir(os.path.join(base_dir, d))
        ]
    except Exception:
        subdirs = []

    for path in subdirs:
        if contains_jpegs(path):
            candidates.append(path)
    return candidates


def start_batch_scan(base_dir: str):
    """
    Startet einen Hintergrund-Thread, der alle Verzeichnisse bis Tiefe 1 analysiert.
    Ergebnisse werden vorab in batch_prepared gelegt.
    """
    global batch_base_dir, batch_dirs, batch_prepared, batch_order, batch_thread, current_batch_index, current_result

    dirs = list_candidate_dirs(base_dir)
    # Reset vorherige Ergebnisse, damit ein neuer Batch-Lauf die Ansicht aktualisiert
    with batch_lock:
        batch_base_dir = base_dir
        batch_dirs = dirs
        batch_prepared = {}
        batch_order = []
        current_batch_index = -1
        current_result = None

    def worker(active_base: str, todo: List[str]):
        global current_result, current_batch_index
        for dir_path in todo:
            with batch_lock:
                if batch_base_dir != active_base:
                    return
                if dir_path in batch_prepared:
                    continue
            try:
                res = analyze_directory(dir_path)
            except Exception as exc:  # pragma: no cover - defensive logging
                logging.error("Batch-Analyse fehlgeschlagen %s: %s", dir_path, exc)
                continue
            with batch_lock:
                if batch_base_dir != active_base:
                    return
                batch_prepared[dir_path] = res
                if dir_path not in batch_order:
                    batch_order.append(dir_path)
                if current_result is None:
                    current_result = res
                    current_batch_index = batch_order.index(dir_path)
                elif current_result and current_result.directory == res.directory:
                    current_batch_index = batch_order.index(dir_path)
            logging.info("Batch vorbereitet: %s", dir_path)

    batch_thread = threading.Thread(target=worker, args=(base_dir, dirs), daemon=True)
    batch_thread.start()
    return len(dirs)


def flatten_images(result: AnalysisResult) -> List[UiImageResult]:
    imgs: List[UiImageResult] = []
    for group in result.groups:
        imgs.extend(group.images)
    return imgs


def switch_to_index(target: int) -> bool:
    """
    Setzt current_result auf die vorbereitete Analyse an Position target.
    """
    global current_result, current_batch_index
    with batch_lock:
        if target < 0 or target >= len(batch_order):
            return False
        dir_path = batch_order[target]
        res = batch_prepared.get(dir_path)
        if not res:
            return False
        current_result = res
        current_batch_index = target
        return True


@app.route("/")
def index():
    global current_result
    current_dir = current_result.directory if current_result else (batch_base_dir or "")
    with batch_lock:
        remaining = max(len(batch_dirs) - len(batch_order), 0)
        batch_info = {
            "base_dir": batch_base_dir,
            "total": len(batch_dirs),
            "prepared": len(batch_order),
            "remaining": remaining,
            "current_pos": current_batch_index + 1 if current_batch_index >= 0 else 0,
            "has_current": current_result is not None,
        }
    return render_template_string(
        BASE_TEMPLATE,
        result=current_result,
        current_dir=current_dir,
        total_groups=len(current_result.groups) if current_result else 0,
        total_images=len(flatten_images(current_result)) if current_result else 0,
        batch_info=batch_info,
    )


@app.route("/analyze", methods=["POST"])
def analyze():
    global current_result
    directory = request.form.get("directory", "").strip()
    if not directory or not os.path.isdir(directory):
        flash("Bitte gültiges Verzeichnis angeben.")
        return redirect(url_for("index"))

    flash(f"Analyse läuft für {directory} …")
    current_result = analyze_directory(directory)
    flash(f"Analyse abgeschlossen: {len(current_result.groups)} Gruppen, {len(flatten_images(current_result))} Bilder.")
    return redirect(url_for("index"))


@app.route("/batch", methods=["POST"])
def batch():
    base_dir = request.form.get("batch_directory", "").strip()
    if not base_dir or not os.path.isdir(base_dir):
        flash("Bitte gültiges Basis-Verzeichnis angeben.")
        return redirect(url_for("index"))

    count = start_batch_scan(base_dir)
    if count == 0:
        flash("Keine passenden JPGs in Basis oder Unterordnern gefunden.")
    else:
        flash(f"Batch gestartet für {base_dir}: {count} Ordner in Warteschlange.")
    return redirect(url_for("index"))


def _navigate(step: int):
    with batch_lock:
        total_ready = len(batch_order)
        target = current_batch_index + step if current_batch_index >= 0 else 0
        remaining = max(len(batch_dirs) - total_ready, 0)
    if switch_to_index(target):
        flash(f"Zeige {current_result.directory}")
    else:
        if total_ready == 0:
            flash("Keine vorbereiteten Ergebnisse (Batch noch nicht fertig?).")
        elif remaining > 0:
            flash("Noch keine weiteren vorbereiteten Ordner verfügbar, bitte kurz warten.")
        else:
            flash("Keine weiteren Ordner in dieser Batch-Liste.")
    return redirect(url_for("index"))


@app.route("/next", methods=["POST"])
def next_dir():
    return _navigate(1)


@app.route("/prev", methods=["POST"])
def prev_dir():
    return _navigate(-1)


@app.route("/cleanup", methods=["POST"])
def cleanup():
    global current_result
    if not current_result:
        flash("Keine Analyse vorhanden.")
        return redirect(url_for("index"))

    # Eingehende keep-Werte sind base64-kodierte Pfade (wegen + in Dateinamen)
    keep_raw = request.form.getlist("keep")
    logging.info("Cleanup raw keep count=%d sample=%s", len(keep_raw), keep_raw[:5])
    keep: Set[str] = set()
    for v in keep_raw:
        try:
            keep.add(base64.urlsafe_b64decode(v.encode("ascii")).decode("utf-8"))
        except Exception:
            # Fallback: ungefiltert übernehmen
            keep.add(v)
    logging.info("Cleanup decoded keep count=%d sample=%s", len(keep), list(keep)[:5])
    mode = request.form.get("mode", "discard")

    all_imgs = flatten_images(current_result)
    remove_paths = [img.info.path for img in all_imgs if img.info.path not in keep]
    logging.info("Cleanup start mode=%s keep_count=%d remove_count=%d dir=%s", mode, len(keep), len(remove_paths), current_result.directory)
    logging.info("Keep sample: %s", list(keep)[:5])
    logging.info("Remove sample: %s", remove_paths[:5])

    discard_dir = os.path.join(current_result.directory, "_discard")
    errors = []
    if mode == "discard":
        try:
            os.makedirs(discard_dir, exist_ok=True)
        except Exception as exc:
            errors.append(f"Discard-Verzeichnis konnte nicht angelegt werden: {exc}")
            logging.error("Discard dir creation failed %s: %s", discard_dir, exc)
        if not os.path.isdir(discard_dir):
            errors.append(f"Discard-Verzeichnis fehlt: {discard_dir}")
            logging.error("Discard dir missing: %s", discard_dir)
        if errors:
            flash("; ".join(errors))
            return redirect(url_for("index"))

    for path in remove_paths:
        try:
            if mode == "delete":
                if os.path.exists(path):
                    os.remove(path)
                    logging.info("Deleted: %s", path)
            else:
                if os.path.exists(path):
                    dest = shutil.move(path, discard_dir)
                    logging.info("Moved: %s -> %s", path, dest)
        except Exception as exc:
            errors.append(f"{path}: {exc}")
            logging.error("Cleanup error %s: %s", path, exc)

    # Artefakte aufräumen
    artifacts = set()
    for img in all_imgs:
        if img.info.heatmap_path:
            artifacts.add(img.info.heatmap_path)
        artifacts.add(img.thumb_path)
    for p in artifacts:
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
    if current_result.heatmap_dir:
        shutil.rmtree(current_result.heatmap_dir, ignore_errors=True)
    if current_result.thumb_dir:
        shutil.rmtree(current_result.thumb_dir, ignore_errors=True)

    if errors:
        flash(f"Bereinigung teilweise abgeschlossen, Fehler: {'; '.join(errors)}")
    else:
        flash(f"Bereinigung abgeschlossen. Entfernt: {len(remove_paths)} Dateien.")

    # optional: erneute Analyse zum Verifizieren
    current_result = analyze_directory(current_result.directory)
    with batch_lock:
        if current_result.directory in batch_prepared:
            batch_prepared[current_result.directory] = current_result
    flash(f"Re-Analyse: {len(current_result.groups)} Gruppen, {len(flatten_images(current_result))} Bilder.")
    return redirect(url_for("index"))


@app.route("/file")
def serve_file():
    encoded = request.args.get("p", "")
    if encoded:
        try:
            path = base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8")
        except Exception:
            path = ""
    else:
        # Fallback: legacy ?path=... (plus-Zeichen könnten zu Leerzeichen werden)
        path = request.args.get("path", "")
    if not path or not os.path.exists(path):
        return "not found", 404
    return send_file(path)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="127.0.0.1", port=port, debug=False)
