# DeDuplicate

Prototyp zur Analyse und Auswahl ähnlicher Fotos. Enthält eine Flask-Weboberfläche, eine Tkinter-Oberfläche und die gemeinsame Bildanalyse.

## Voraussetzungen

Python 3, Pillow, NumPy, scikit-image und Flask. Für die Desktop-Oberfläche wird außerdem Tkinter benötigt.

```bash
python -m pip install Pillow numpy scikit-image Flask
python web_app.py
```

Die Weboberfläche lauscht standardmäßig auf `127.0.0.1:5000`. Alternativ startet `python deduplicate_app.py` die Desktop-Oberfläche.

## Status

Experimenteller Stand. Aufräumfunktionen verändern Dateien; vor dem Einsatz an einer Kopie testen. Die Erkennung und die Oberflächen sind noch nicht umfassend geprüft.
