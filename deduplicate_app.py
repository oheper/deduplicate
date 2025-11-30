#!/usr/bin/env python3
import os
import shutil
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from typing import Dict, Optional

from PIL import Image, ImageTk

from clean_images import analyze_directory, AnalysisResult, UiGroupResult, UiImageResult

LOG_PATH = os.path.join(os.path.dirname(__file__), "deduplicate_app.log")
MAX_PIXMAPS = int(os.getenv("DEDUP_PIXMAP_LIMIT", "200"))  # Sicherheitslimit für Pixmaps
FORCE_NO_IMAGES = bool(int(os.getenv("DEDUP_FORCE_NO_IMAGES", "0")))


def log_event(msg: str):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{msg}\n")
    except Exception:
        # best-effort: don't crash UI due to logging
        pass
    try:
        # Hilft beim Live-Mitlesen im Terminal vor dem X-Crash
        print(msg, flush=True)
    except Exception:
        pass


class DeduplicateApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("DeDuplicate – Desktop")
        self.geometry("1200x800")

        self.current_dir = os.getcwd()
        self.analysis_result: Optional[AnalysisResult] = None
        self.selection_vars: Dict[str, tk.BooleanVar] = {}
        self.photo_cache: Dict[str, ImageTk.PhotoImage] = {}
        self.running = False
        self.thumb_counter = 0
        self.thumb_limit_hit = False
        self.show_thumbs = tk.BooleanVar(value=False)  # standardmäßig aus, um X-Pixmap-Fehler zu vermeiden
        self.disable_images = FORCE_NO_IMAGES
        self.groups_per_page = int(os.getenv("DEDUP_GROUPS_PER_PAGE", "25"))
        self.current_page = 0

        self.path_var = tk.StringVar(value=self.current_dir)
        self.status_var = tk.StringVar(value="Ordner auswählen und auf „Analyse starten“ klicken.")
        self.cleanup_mode = tk.StringVar(value="discard")

        self._build_layout()
        self.load_directory(self.current_dir)
        log_event("App gestartet")
        log_event(f"Pixmaps-Limit: {MAX_PIXMAPS}, disable_images={self.disable_images}, show_thumbs_init={self.show_thumbs.get()}")

    # ----------------------------------------------------- UI Aufbau
    def _build_layout(self):
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        controls = ttk.Frame(self, padding=8)
        controls.grid(row=0, column=0, columnspan=2, sticky="ew")
        controls.columnconfigure(1, weight=1)

        ttk.Label(controls, text="Ordner:").grid(row=0, column=0, sticky="w", padx=(0, 4))
        self.path_entry = ttk.Entry(controls, textvariable=self.path_var)
        self.path_entry.grid(row=0, column=1, sticky="ew")
        ttk.Button(controls, text="Wählen…", command=self.choose_directory).grid(row=0, column=2, padx=4)
        ttk.Button(controls, text="Hoch", command=self.go_up).grid(row=0, column=3, padx=4)
        ttk.Button(controls, text="Analyse starten", command=self.run_analysis).grid(row=0, column=4, padx=4)
        self.cleanup_btn = ttk.Button(controls, text="Bereinigen", command=self.apply_cleanup, state="disabled")
        self.cleanup_btn.grid(row=0, column=5, padx=(4, 0))
        ttk.Checkbutton(controls, text="Thumbnails anzeigen (Preview-Knopf)", variable=self.show_thumbs).grid(row=0, column=6, padx=8)
        ttk.Label(controls, text=f"Pixmaps-Limit: {MAX_PIXMAPS} (per DEDUP_PIXMAP_LIMIT)").grid(row=0, column=7, padx=8)
        self.page_label = ttk.Label(controls, text="")
        self.page_label.grid(row=0, column=8, padx=8)
        ttk.Button(controls, text="◀", command=self.prev_page).grid(row=0, column=9, padx=2)
        ttk.Button(controls, text="▶", command=self.next_page).grid(row=0, column=10, padx=2)

        mode_box = ttk.LabelFrame(controls, text="Bereinigungsmodus")
        mode_box.grid(row=1, column=0, columnspan=6, sticky="ew", pady=(8, 0))
        ttk.Radiobutton(
            mode_box, text="In _discard verschieben (sicherer)", value="discard", variable=self.cleanup_mode
        ).grid(row=0, column=0, padx=6, pady=4)
        ttk.Radiobutton(
            mode_box, text="Endgültig löschen", value="delete", variable=self.cleanup_mode
        ).grid(row=0, column=1, padx=6, pady=4)

        # Verzeichnis-Browser links
        browser = ttk.LabelFrame(self, text="Unterordner", padding=8)
        browser.grid(row=1, column=0, sticky="nsw")
        browser.rowconfigure(0, weight=1)
        browser.columnconfigure(0, weight=1)
        self.dir_list = tk.Listbox(browser, width=30, activestyle="dotbox")
        self.dir_list.grid(row=0, column=0, sticky="nsew")
        self.dir_list.bind("<Double-1>", self.open_subdir)
        scroll = ttk.Scrollbar(browser, orient="vertical", command=self.dir_list.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.dir_list.configure(yscrollcommand=scroll.set)

        # Analyse-Resultate rechts (scrollbar via Canvas)
        result_frame = ttk.Frame(self, padding=8)
        result_frame.grid(row=1, column=1, sticky="nsew")
        result_frame.rowconfigure(0, weight=1)
        result_frame.columnconfigure(0, weight=1)

        self.canvas = tk.Canvas(result_frame)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas_scroll = ttk.Scrollbar(result_frame, orient="vertical", command=self.canvas.yview)
        self.canvas_scroll.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=self.canvas_scroll.set)
        self.results_inner = ttk.Frame(self.canvas)
        self.inner_window = self.canvas.create_window((0, 0), window=self.results_inner, anchor="nw")
        self.results_inner.bind(
            "<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.inner_window, width=e.width))

        status = ttk.Frame(self, padding=8)
        status.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.status_label = ttk.Label(status, textvariable=self.status_var)
        self.status_label.grid(row=0, column=0, sticky="w")

    # ----------------------------------------------------- Navigation
    def choose_directory(self):
        new_dir = filedialog.askdirectory(initialdir=self.current_dir)
        if new_dir:
            self.load_directory(new_dir)

    def go_up(self):
        parent = os.path.abspath(os.path.join(self.current_dir, os.pardir))
        self.load_directory(parent)

    def prev_page(self):
        if not self.analysis_result:
            return
        if self.current_page > 0:
            self.current_page -= 1
            self.render_results(self.analysis_result)

    def next_page(self):
        if not self.analysis_result:
            return
        total_pages = (len(self.analysis_result.groups) - 1) // self.groups_per_page
        if self.current_page < total_pages:
            self.current_page += 1
            self.render_results(self.analysis_result)

    def open_subdir(self, event=None):
        selection = self.dir_list.curselection()
        if not selection:
            return
        name = self.dir_list.get(selection[0])
        target = os.path.join(self.current_dir, name)
        self.load_directory(target)

    def load_directory(self, path: str):
        if not os.path.isdir(path):
            messagebox.showerror("Fehler", f"'{path}' ist kein Ordner.")
            return
        self.current_dir = os.path.abspath(path)
        self.path_var.set(self.current_dir)
        subdirs = sorted(
            [d for d in os.listdir(self.current_dir) if os.path.isdir(os.path.join(self.current_dir, d))]
        )
        self.dir_list.delete(0, tk.END)
        for name in subdirs:
            self.dir_list.insert(tk.END, name)
        self.set_status("Bereit. Starte eine Analyse für den Ordner.", ok=True)
        self.clear_results()
        log_event(f"Verzeichnis gewechselt: {self.current_dir}")

    # ----------------------------------------------------- Analyse
    def run_analysis(self):
        if self.running:
            return
        if not os.path.isdir(self.current_dir):
            messagebox.showerror("Fehler", "Bitte einen gültigen Ordner wählen.")
            return
        self.running = True
        self.cleanup_btn.configure(state="disabled")
        self.set_status("Analysiere… bitte warten.", ok=True)
        log_event(f"Analyse gestartet: {self.current_dir}, show_thumbs={self.show_thumbs.get()}, disable_images={self.disable_images}")
        threading.Thread(target=self._analyze_thread, args=(self.current_dir,), daemon=True).start()

    def _analyze_thread(self, directory: str):
        try:
            result = analyze_directory(directory)
            self.after(0, lambda: self._analysis_done(result))
        except Exception as exc:
            self.after(0, lambda: self._analysis_failed(str(exc)))

    def _analysis_done(self, result: AnalysisResult):
        self.running = False
        self.analysis_result = result
        self.current_page = 0
        self.render_results(result)
        if result.groups:
            self.cleanup_btn.configure(state="normal")
        else:
            self.cleanup_btn.configure(state="disabled")
        self.set_status(f"Analyse abgeschlossen – {len(result.groups)} Gruppen gefunden.", ok=True)
        log_event(f"Analyse abgeschlossen: {len(result.groups)} Gruppen, Verzeichnis={result.directory}")

    def _analysis_failed(self, msg: str):
        self.running = False
        self.cleanup_btn.configure(state="disabled")
        self.set_status(f"Analyse fehlgeschlagen: {msg}", ok=False)
        messagebox.showerror("Analyse fehlgeschlagen", msg)
        log_event(f"Analyse fehlgeschlagen: {msg}")

    # ----------------------------------------------------- Rendering
    def clear_results(self, keep_analysis: bool = False):
        for child in self.results_inner.winfo_children():
            child.destroy()
        self.photo_cache.clear()
        self.selection_vars.clear()
        try:
            names = list(self.tk.call("image", "names"))
            if names:
                log_event(f"Lösche {len(names)} Tk-Images vor Neu-Render: {names[:5]}{'...' if len(names) > 5 else ''}")
                for name in names:
                    try:
                        self.tk.call("image", "delete", name)
                    except Exception as exc:
                        log_event(f"Image delete failed {name}: {exc}")
        except Exception as exc:
            log_event(f"Fehler beim Aufräumen der Images: {exc}")
        if not keep_analysis:
            self.analysis_result = None
            self.cleanup_btn.configure(state="disabled")
        self.thumb_counter = 0
        self.thumb_limit_hit = False
        self.canvas.yview_moveto(0)
        self.page_label.config(text="")

    def render_results(self, result: AnalysisResult):
        self.clear_results(keep_analysis=True)
        total = len(result.groups)
        if not total:
            ttk.Label(self.results_inner, text="Keine JPG-Dateien gefunden.").grid(sticky="w")
            return

        start = self.current_page * self.groups_per_page
        end = min(start + self.groups_per_page, total)
        page_groups = result.groups[start:end]
        self.page_label.config(text=f"Seite {self.current_page + 1}/{(total - 1) // self.groups_per_page + 1}")
        log_event(f"Render Seite {self.current_page + 1}: Gruppen {start} bis {end - 1}")

        row = 0
        for group in page_groups:
            self._render_group(group, row)
            row += 1

        try:
            names = list(self.tk.call("image", "names"))
            log_event(f"Render fertig: Tk images count={len(names)} names={names[:5]}{'...' if len(names) > 5 else ''}")
        except Exception as exc:
            log_event(f"Render fertig: image names failed: {exc}")

        log_event("Render komplett abgeschlossen.")

    def _render_group(self, group: UiGroupResult, row_index: int):
        try:
            frame = ttk.LabelFrame(self.results_inner, text=f"Gruppe {group.key}", padding=8)
            frame.grid(row=row_index, column=0, sticky="ew", pady=6)
            cols = 3
            log_event(f"Render starte Gruppe {group.key}, Bilder={len(group.images)}")
            for idx, img in enumerate(group.images):
                col = idx % cols
                r = idx // cols
                box = ttk.Frame(frame, padding=6, relief="groove")
                box.grid(row=r, column=col, padx=6, pady=6, sticky="nw")
                self._render_image_box(box, img)
            log_event(f"Gruppe gerendert: {group.key}, Bilder={len(group.images)}")
            log_event(f"Pixmaps nach Gruppe {group.key}: {self.thumb_counter}/{MAX_PIXMAPS}")
        except Exception as exc:
            log_event(f"Fehler beim Rendern Gruppe {group.key}: {exc}")

    def _render_image_box(self, parent: ttk.Frame, img: UiImageResult):
        try:
            log_event(f"Render Bild start (text-only): {img.info.path}")
            ttk.Label(parent, text="Preview", width=22, anchor="center").grid(row=0, column=0, sticky="n")
            show_btn = ttk.Button(parent, text="Vorschau", command=lambda p=img.thumb_path: self.show_preview(p))
            if self.disable_images:
                show_btn.state(["disabled"])
            show_btn.grid(row=1, column=0, pady=(2, 0))

            keep_default = img.is_best and not img.is_broken
            var = tk.BooleanVar(value=keep_default)
            self.selection_vars[img.info.path] = var
            check = ttk.Checkbutton(parent, text="Behalten", variable=var)
            check.grid(row=2, column=0, sticky="w", pady=(4, 0))

            meta = (
                f"{img.info.filename}\n"
                f"Score {img.info.score:.1f} | detail={img.info.detail:.2f} | flat={img.info.flat_fraction:.2f}\n"
                f"{img.info.width}×{img.info.height}px – {img.info.size_bytes} bytes\n"
                f"seg={img.info.segment_suspect} load_fail={img.info.load_failed}\n"
                f"Zeit: {img.info.time_key}"
            )
            ttk.Label(parent, text=meta, justify="left").grid(row=3, column=0, sticky="w", pady=(4, 0))

            if img.is_broken:
                warn = ttk.Label(parent, text="Markiert als verdächtig/duplikat", foreground="#b30000")
                warn.grid(row=4, column=0, sticky="w", pady=(2, 0))
        except Exception as exc:
            log_event(f"Fehler beim Rendern Bild {img.info.path}: {exc}")

    def _load_photo(self, path: str) -> ImageTk.PhotoImage:
        # Robust thumbnail loader: avoids 0x0 pixmaps that can crash X.
        placeholder_size = (180, 180)
        try:
            img = Image.open(path)
            img.thumbnail(placeholder_size)
            if img.width == 0 or img.height == 0:
                raise ValueError("empty image")
        except Exception as exc:
            log_event(f"Thumbnail-Fallback für {path}: {exc}")
            img = Image.new("RGB", placeholder_size, color="#888888")

        try:
            if img.width <= 0 or img.height <= 0:
                log_event(f"PhotoImage Skip (0 size) -> Placeholder: {path}")
                img = Image.new("RGB", placeholder_size, color="#888888")
            log_event(f"PhotoImage erstellen: {path}, size={img.width}x{img.height}, mode={img.mode}")
            return ImageTk.PhotoImage(img)
        except Exception as exc:
            log_event(f"PhotoImage-Fallback für {path}: {exc}")
            img = Image.new("RGB", placeholder_size, color="#888888")
            return ImageTk.PhotoImage(img)

    def show_preview(self, thumb_path: str):
        if self.disable_images:
            log_event("Preview angefragt, aber Bilder disabled.")
            return
        try:
            log_event(f"Preview öffnen: {thumb_path}")
            top = tk.Toplevel(self)
            top.title(os.path.basename(thumb_path))
            img = self._load_photo(thumb_path)
            lbl = ttk.Label(top, image=img)
            lbl.image = img  # keep ref
            lbl.pack()
            top.after(100, lambda: log_event(f"Preview window open images={self.tk.call('image','names')}"))
            def on_close():
                try:
                    self.tk.call("image", "delete", lbl.image)
                except Exception:
                    pass
                top.destroy()
            top.protocol("WM_DELETE_WINDOW", on_close)
        except Exception as exc:
            log_event(f"Preview fehlgeschlagen: {exc}")

    # ----------------------------------------------------- Bereinigung
    def apply_cleanup(self):
        if not self.analysis_result:
            messagebox.showinfo("Keine Analyse", "Bitte zuerst eine Analyse durchführen.")
            return

        remove_paths = [p for p, var in self.selection_vars.items() if not var.get()]
        if not remove_paths:
            messagebox.showinfo("Nichts zu tun", "Alle Bilder sind ausgewählt. Nichts zu löschen/verschieben.")
            return

        mode = self.cleanup_mode.get()
        if mode == "delete":
            question = f"{len(remove_paths)} Dateien endgültig löschen?"
        else:
            question = f"{len(remove_paths)} Dateien nach _discard verschieben?"

        if not messagebox.askyesno("Bereinigen", question):
            return

        errors = []
        discard_dir = os.path.join(self.current_dir, "_discard")
        if mode == "discard":
            os.makedirs(discard_dir, exist_ok=True)

        for path in remove_paths:
            try:
                if mode == "delete":
                    if os.path.exists(path):
                        os.remove(path)
                else:
                    if os.path.exists(path):
                        shutil.move(path, discard_dir)
            except Exception as exc:
                errors.append(f"{path}: {exc}")

        # Analyse-Artefakte entfernen (Heatmaps/Thumbnails)
        artifacts = set()
        for group in self.analysis_result.groups:
            for img in group.images:
                if img.info.heatmap_path:
                    artifacts.add(img.info.heatmap_path)
                artifacts.add(img.thumb_path)
        for p in artifacts:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                continue
        if self.analysis_result.thumb_dir:
            try:
                shutil.rmtree(self.analysis_result.thumb_dir, ignore_errors=True)
            except Exception:
                pass
        if getattr(self.analysis_result, "heatmap_dir", ""):
            try:
                shutil.rmtree(self.analysis_result.heatmap_dir, ignore_errors=True)
            except Exception:
                pass

        if errors:
            messagebox.showwarning("Fertig mit Fehlern", "\n".join(errors))
            self.set_status("Bereinigung teilweise abgeschlossen – siehe Hinweis.", ok=False)
        else:
            self.set_status("Bereinigung abgeschlossen. Gern erneut analysieren.", ok=True)
        self.cleanup_btn.configure(state="disabled")
        self.clear_results()

    # ----------------------------------------------------- Helpers
    def set_status(self, msg: str, ok: bool = True):
        self.status_var.set(msg)
        color = "black" if ok else "#b30000"
        self.status_label.configure(foreground=color)


def main():
    app = DeduplicateApp()
    app.mainloop()


if __name__ == "__main__":
    main()
