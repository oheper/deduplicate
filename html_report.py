import os
import html
from dataclasses import dataclass
from typing import List, Dict
from PIL import Image


@dataclass
class HtmlImageEntry:
    filename: str
    path: str
    score: float
    is_best: bool
    is_broken: bool

    res_score: float
    size_score: float
    jpg_q: float

    detail: float
    detail_raw: float
    flat_fraction: float
    gray_std: float

    width: int
    height: int
    size_bytes: int

    segment_suspect: bool
    load_failed: bool
    exif_time: str
    heatmap_path: str


def make_thumbnail(src_path: str, dst_path: str, max_size=300):
    """
    Erstellt ein Thumbnail; legt bei Fehlern einen Platzhalter an, damit Pfade existieren.
    """
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    try:
        img = Image.open(src_path)
        img.thumbnail((max_size, max_size))
    except Exception:
        # Fallback: neutraler Platzhalter
        img = Image.new("RGB", (max_size, max_size), color="#cccccc")
    try:
        img.save(dst_path, quality=85)
    except Exception:
        # letzter Fallback
        try:
            img.save(dst_path)
        except Exception:
            pass


def write_html_report(groups: Dict[str, List[HtmlImageEntry]], out_path: str, thumb_dir: str):
    os.makedirs(thumb_dir, exist_ok=True)
    thumb_dir = os.path.abspath(thumb_dir)

    html_header = """
<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="UTF-8">
<title>Bild-Deduplikation – Report</title>
<style>
body { font-family: Arial, sans-serif; margin:20px; background:#f4f4f4; }
.group { margin-bottom:40px; }
.group-title { font-size:20px; margin-bottom:10px; }
.row { display:flex; gap:12px; flex-wrap:wrap; }
.thumb-box { background:white; padding:8px; border-radius:8px; text-align:center; width:260px; position:relative; box-shadow:0 2px 6px rgba(0,0,0,0.08); }
.thumb-box img { width:100%; border-radius:6px; border:3px solid transparent; }
.thumb-box.best img { border-color:#2ecc71; }
.thumb-box.broken img { border-color:#e74c3c; }
.score { font-size:12px; color:#333; margin-top:4px; line-height:1.25em; }
.select-toggle { position:absolute; top:6px; left:6px; background:white; padding:4px; border-radius:4px; box-shadow:0 1px 2px rgba(0,0,0,0.12); }
.faded { opacity:0.45; }
.controls { position:sticky; top:0; background:#f4f4f4; padding:10px 0; margin-bottom:10px; display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
.controls button { padding:8px 10px; border:0; border-radius:4px; cursor:pointer; box-shadow:0 1px 3px rgba(0,0,0,0.12); background:#3498db; color:#fff; }
.controls button.secondary { background:#888; }
.controls button.danger { background:#e74c3c; }
.pill { font-size:12px; color:#555; }
a { color:#3498db; text-decoration:none; }
a:hover { text-decoration:underline; }
</style>
</head>
<body>
<h1>Bild-Deduplikation – HTML-Report</h1>
<div class="controls">
  <button id="select-best">Nur Beste markieren</button>
  <button id="select-all" class="secondary">Alle</button>
  <button id="select-none" class="secondary">Keine</button>
  <span class="pill" id="sel-count">0 ausgewählt</span>
  <button id="download-move" title="Unmarkierte in _discard verschieben">Script: Unmarkierte verschieben</button>
  <button id="download-delete" class="danger" title="Unmarkierte löschen">Script: Unmarkierte löschen</button>
  <button id="copy-script" class="secondary" title="Letztes erzeugtes Script in die Zwischenablage kopieren">Script kopieren</button>
</div>
<div id="script-box" style="display:none; margin-bottom:16px;">
  <div class="pill" id="script-label"></div>
  <textarea id="script-text" style="width:100%; height:200px;"></textarea>
</div>
"""

    # Raw-String, damit Backslashes in JS-RegEx nicht von Python als Escape gewertet werden
    html_footer = r"""
<script>
(() => {
  const boxes = Array.from(document.querySelectorAll('.thumb-box'));
  const countEl = document.getElementById('sel-count');
  const THUMB_DIR = boxes.length ? (boxes[0].dataset.thumb || '').replace(/[\/\\\\][^\/\\\\]*$/, '') : '';
  const scriptBox = document.getElementById('script-box');
  const scriptText = document.getElementById('script-text');
  const scriptLabel = document.getElementById('script-label');

  const updateCount = () => {
    const selected = boxes.filter(b => b.querySelector('input[type=checkbox]').checked).length;
    countEl.textContent = `${selected} ausgewählt`;
  };
  boxes.forEach(b => b.querySelector('input[type=checkbox]').addEventListener('change', updateCount));

  document.getElementById('select-all').onclick = () => { boxes.forEach(b => b.querySelector('input').checked = true); updateCount(); };
  document.getElementById('select-none').onclick = () => { boxes.forEach(b => b.querySelector('input').checked = false); updateCount(); };
  document.getElementById('select-best').onclick = () => {
    boxes.forEach(b => b.querySelector('input').checked = b.dataset.best === '1');
    updateCount();
  };

  function buildScript(action) {
    const unselected = boxes.filter(b => !b.querySelector('input').checked);
    if (!unselected.length) {
      alert('Nichts abgewählt – kein Script nötig.');
      return;
    }
    const paths = unselected.map(b => b.dataset.path);
    const heatmaps = unselected.map(b => b.dataset.heatmap).filter(Boolean);
    const thumbs = unselected.map(b => b.dataset.thumb).filter(Boolean);

    const lines = [];
    lines.push('#!/usr/bin/env bash');
    lines.push('set -euo pipefail');
    lines.push('');
    lines.push('report_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"');
    lines.push('discard_dir="$report_dir/_discard"');
    if (action === 'move') {
      lines.push('mkdir -p "$discard_dir"');
      lines.push('');
      lines.push('echo "Verschiebe unmarkierte Dateien nach $discard_dir"');
      lines.push('while IFS= read -r p; do');
      lines.push('  [ -e "$p" ] || { echo "Skip (fehlt): $p"; continue; }');
      lines.push('  mv -n "$p" "$discard_dir"/');
      lines.push('done <<\'EOF_FILES\'');
      lines.push(paths.join('\n'));
      lines.push('EOF_FILES');
    } else {
      lines.push('');
      lines.push('echo "Lösche unmarkierte Dateien"');
      lines.push('while IFS= read -r p; do');
      lines.push('  [ -e "$p" ] || { echo "Skip (fehlt): $p"; continue; }');
      lines.push('  rm -f "$p"');
      lines.push('done <<\'EOF_FILES\'');
      lines.push(paths.join('\n'));
      lines.push('EOF_FILES');
    }

    const extra = heatmaps.concat(thumbs);
    const extraDirs = Array.from(new Set(extra.map(p => p ? p.replace(/[\/\\\\][^\/\\\\]*$/, '') : '').filter(Boolean)));
    if (extra.length) {
      lines.push('');
      lines.push('echo "Aufräumen (Heatmaps/Thumbnails)"');
      lines.push('while IFS= read -r p; do');
      lines.push('  [ -e "$p" ] || continue');
      lines.push('  rm -f "$p"');
      lines.push('done <<\'EOF_EXTRA\'');
      lines.push(extra.join('\n'));
      lines.push('EOF_EXTRA');
    }
    if (extraDirs.length) {
      lines.push('');
      lines.push('echo "Leere Heatmap/Thumb-Verzeichnisse entfernen"');
      lines.push('while IFS= read -r d; do');
      lines.push('  [ -d "$d" ] || continue');
      lines.push('  find "$d" -type d -empty -delete 2>/dev/null || true');
      lines.push('done <<\'EOF_DIRS\'');
      lines.push(extraDirs.join('\n'));
      lines.push('EOF_DIRS');
    }

    lines.push('');
    lines.push('# Thumbnails-Verzeichnis partiell aufräumen');
    if (THUMB_DIR) {
      lines.push('thumb_dir=' + JSON.stringify(THUMB_DIR));
      lines.push('if [ -d "$thumb_dir" ]; then find "$thumb_dir" -type d -empty -delete 2>/dev/null || true; fi');
    }

    const script = lines.join('\n') + '\n';
    const blob = new Blob([script], {type: 'text/x-shellscript'});
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = action === 'move' ? 'apply_selection_move.sh' : 'apply_selection_delete.sh';
    a.style.display = 'none';
    document.body.appendChild(a);
    try {
      a.click();
    } catch (err) {
      console.warn('Download-Fallback:', err);
    }
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 0);

    // Ansicht anpassen: unselektierte ausgrauen
    unselected.forEach(b => b.classList.add('faded'));

    // Script sichtbar machen als Fallback zum Kopieren
    scriptText.value = script;
    scriptLabel.textContent = `Letztes Script (${a.download})`;
    scriptBox.style.display = 'block';
  }

  document.getElementById('download-move').onclick = () => buildScript('move');
  document.getElementById('download-delete').onclick = () => buildScript('delete');
  document.getElementById('copy-script').onclick = () => {
    if (!scriptText.value) {
      alert('Noch kein Script erzeugt.');
      return;
    }
    scriptText.select();
    document.execCommand('copy');
    scriptLabel.textContent = scriptLabel.textContent + ' – kopiert';
  };

  updateCount();
})();
</script>
</body>
</html>
"""

    rows_html = []

    for key, entries in sorted(groups.items()):
        rows_html.append(
            f'<div class="group"><div class="group-title">{html.escape(key)}</div><div class="row">'
        )

        for e in entries:
            base_name, _ = os.path.splitext(e.filename)
            thumb_name = f"{key}_{base_name}.jpg"
            thumb_path = os.path.join(thumb_dir, thumb_name)

            if not os.path.exists(thumb_path):
                make_thumbnail(e.path, thumb_path)
            thumb_path = os.path.abspath(thumb_path)
            heatmap_path = os.path.abspath(e.heatmap_path) if e.heatmap_path else ""

            cls = "thumb-box"
            if e.is_best:
                cls += " best"
            elif e.is_broken:
                cls += " broken"

            rows_html.append(f"""
<div class="{cls}" data-path="{html.escape(os.path.abspath(e.path))}" data-heatmap="{html.escape(heatmap_path)}" data-thumb="{html.escape(thumb_path)}" data-best={"1" if e.is_best else "0"}>
  <label class="select-toggle" title="Auswahl umschalten">
    <input type="checkbox" {"checked" if e.is_best else ""}>
  </label>
  <img src="{html.escape(thumb_path)}">
  <div class="score">
    <b>Score:</b> {e.score:.1f}<br>
    res={e.res_score:.2f} size={e.size_score:.2f} jpg={e.jpg_q:.2f}<br>
    detail_eff={e.detail:.2f} raw={e.detail_raw:.2f}<br>
    flat={e.flat_fraction:.2f}  gray_std={e.gray_std:.1f}<br>
    {e.width}×{e.height}px – {e.size_bytes} bytes<br>
    seg={str(e.segment_suspect).lower()} load={str(e.load_failed).lower()}<br>
    exif={html.escape(e.exif_time)}<br>
    <a href="{html.escape(e.path)}" target="_blank">Original</a>
    {" | <a href=\"" + html.escape(heatmap_path) + "\" target=\"_blank\">Heatmap</a>" if heatmap_path else ""}
  </div>
  <div>{html.escape(e.filename)}</div>
</div>
""")

        rows_html.append("</div></div>")

    content = html_header + "\n".join(rows_html) + html_footer
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(content)
