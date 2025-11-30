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
          <div class="group-block">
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
              <div class="card" data-score="{{ "%.1f"|format(img.info.score) }}" data-path="{{ img.info.path }}"
                   data-pixels="{{ img.info.width * img.info.height }}" data-size="{{ img.info.size_bytes }}"
                   data-hash="{{ img.info.file_hash }}">
                    <img loading="lazy" class="thumb {% if img.is_best %}best{% elif img.is_broken %}bad{% endif %}"
                         src="{{ url_for('serve_file') }}?p={{ img.thumb_path|b64p }}">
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
      <p>Verzeichnis wählen und Analyse starten. Ergebnisse erscheinen hier.</p>
    {% endif %}
  </main>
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
  </script>
</body>
</html>
"""


def flatten_images(result: AnalysisResult) -> List[UiImageResult]:
    imgs: List[UiImageResult] = []
    for group in result.groups:
        imgs.extend(group.images)
    return imgs


@app.route("/")
def index():
    global current_result
    current_dir = current_result.directory if current_result else ""
    return render_template_string(
        BASE_TEMPLATE,
        result=current_result,
        current_dir=current_dir,
        total_groups=len(current_result.groups) if current_result else 0,
        total_images=len(flatten_images(current_result)) if current_result else 0,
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
    port = int(os.getenv("PORT", "5000"))
    app.run(host="127.0.0.1", port=port, debug=False)
