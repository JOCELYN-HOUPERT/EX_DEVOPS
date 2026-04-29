#!/usr/bin/env python3
"""
Comparateur de Bons de Livraison - compare_bl.py
================================================
Compare un dossier d'anciens PDFs vs un dossier de nouveaux PDFs.
Vérifie :
  - Structure : présence logo, code-barre, tableau(x)
  - Contenu   : informations clés présentes malgré condensation
  - Pages     : nb de pages (moins = OK si contenu conservé)

Usage :
  python compare_bl.py --old dossier_ancien/ --new dossier_nouveau/ --out rapport.html

Le script apparie les fichiers par nom (même nom dans les deux dossiers).
Si les noms diffèrent, voir --match-by ci-dessous.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

try:
    import pdfplumber
except ImportError:
    sys.exit("❌ pdfplumber manquant. Installez-le : pip install pdfplumber")

try:
    from PIL import Image
except ImportError:
    Image = None

# ─────────────────────────────────────────────
# Configuration – adaptez à votre contexte
# ─────────────────────────────────────────────
CONFIG = {
    # Mots-clés qui signalent la présence d'un tableau (insensible à la casse)
    "table_keywords": ["qté", "quantité", "désignation", "référence", "ref", "p.u.", "montant", "total", "ht", "tva"],
    # Mots-clés métier obligatoires dans chaque BL (au moins N% trouvés)
    "required_keywords": ["bon de livraison", "client", "commande", "livraison", "date", "adresse"],
    "required_keywords_threshold": 0.6,   # 60 % des mots-clés obligatoires attendus
    # Seuil de similarité texte pour considérer le contenu conservé (0-1)
    "content_similarity_threshold": 0.45,
    # Une image dans le 1/5 supérieur de la page = logo probable
    "logo_zone_ratio": 0.20,
    # Tolérance page : nouveau peut avoir max X pages de moins sans alerte
    "page_reduction_warning": 0,          # 0 = toujours noter, >0 = tolérance
    # Résolution de rasterisation pour détection visuelle (dpi)
    "render_dpi": 72,                     # Bas = rapide, 150 = précis
}

# ─────────────────────────────────────────────
# Structures de données
# ─────────────────────────────────────────────
@dataclass
class PageAnalysis:
    page_num: int
    has_table: bool = False
    has_barcode: bool = False
    has_image_top: bool = False
    text: str = ""
    table_count: int = 0

@dataclass
class DocAnalysis:
    path: str
    page_count: int = 0
    pages: list = field(default_factory=list)
    full_text: str = ""
    keywords_found: list = field(default_factory=list)
    keywords_missing: list = field(default_factory=list)
    has_logo: bool = False
    has_barcode: bool = False
    has_table: bool = False
    error: Optional[str] = None

@dataclass
class CompareResult:
    name: str
    old_path: str
    new_path: str
    status: str = "OK"       # OK | WARNING | ERROR | MISSING
    issues: list = field(default_factory=list)
    infos: list = field(default_factory=list)
    old: Optional[DocAnalysis] = None
    new: Optional[DocAnalysis] = None
    similarity: float = 0.0

# ─────────────────────────────────────────────
# Analyse d'un seul PDF
# ─────────────────────────────────────────────
def analyse_pdf(pdf_path: str) -> DocAnalysis:
    doc = DocAnalysis(path=pdf_path)
    p = Path(pdf_path)
    if not p.exists():
        doc.error = "Fichier introuvable"
        return doc

    try:
        with pdfplumber.open(pdf_path) as pdf:
            doc.page_count = len(pdf.pages)
            all_text_parts = []

            for i, page in enumerate(pdf.pages):
                pa = PageAnalysis(page_num=i + 1)

                # ── Texte ──────────────────────────────────────────────
                raw_text = page.extract_text() or ""
                pa.text = raw_text
                all_text_parts.append(raw_text)
                text_lower = raw_text.lower()

                # ── Tableaux (via pdfplumber) ──────────────────────────
                tables = page.extract_tables() or []
                if tables:
                    pa.has_table = True
                    pa.table_count = len(tables)
                else:
                    # Fallback : mots-clés caractéristiques d'un tableau
                    kw_hits = sum(1 for k in CONFIG["table_keywords"] if k in text_lower)
                    if kw_hits >= 2:
                        pa.has_table = True

                # ── Code-barre (heuristique : suite de chiffres 8-13+) ─
                barcode_pattern = r'\b\d{8,20}\b'
                if re.search(barcode_pattern, raw_text):
                    pa.has_barcode = True

                # ── Images (logo haut de page) ─────────────────────────
                images = page.images or []
                h = float(page.height) if page.height else 1
                for img in images:
                    top = img.get("top", img.get("y0", h))
                    if top / h <= CONFIG["logo_zone_ratio"]:
                        pa.has_image_top = True
                        break

                doc.pages.append(pa)

            doc.full_text = "\n".join(all_text_parts)
            text_low = doc.full_text.lower()

            # ── Agrégats document ────────────────────────────────────
            doc.has_logo = any(p.has_image_top for p in doc.pages)
            doc.has_barcode = any(p.has_barcode for p in doc.pages)
            doc.has_table = any(p.has_table for p in doc.pages)

            # ── Mots-clés obligatoires ───────────────────────────────
            for kw in CONFIG["required_keywords"]:
                if kw in text_low:
                    doc.keywords_found.append(kw)
                else:
                    doc.keywords_missing.append(kw)

    except Exception as e:
        doc.error = str(e)

    return doc


# ─────────────────────────────────────────────
# Similarité texte rapide (pas de lib externe)
# ─────────────────────────────────────────────
def text_similarity(a: str, b: str) -> float:
    """Ratio de similarité entre deux textes (0-1). Utilise SequenceMatcher stdlib."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    # Travail sur tokens (mots) pour être plus rapide que char-by-char
    tokens_a = set(re.findall(r'\w+', a.lower()))
    tokens_b = set(re.findall(r'\w+', b.lower()))
    if not tokens_a and not tokens_b:
        return 1.0
    intersection = tokens_a & tokens_b
    union = tokens_a | tokens_b
    return len(intersection) / len(union)  # Jaccard


# ─────────────────────────────────────────────
# Comparaison d'une paire
# ─────────────────────────────────────────────
def compare_pair(name: str, old_path: str, new_path: str) -> CompareResult:
    result = CompareResult(name=name, old_path=old_path, new_path=new_path)

    old = analyse_pdf(old_path)
    new = analyse_pdf(new_path)
    result.old = old
    result.new = new

    # Erreurs bloquantes
    if old.error:
        result.status = "ERROR"
        result.issues.append(f"Ancien PDF illisible : {old.error}")
        return result
    if new.error:
        result.status = "ERROR"
        result.issues.append(f"Nouveau PDF illisible : {new.error}")
        return result

    issues = []
    infos = []

    # ── 1. Structure : logo ──────────────────────────────────────────
    if old.has_logo and not new.has_logo:
        issues.append("Logo absent du nouveau document (présent dans l'ancien)")
    elif not old.has_logo and not new.has_logo:
        infos.append("Logo non détecté dans les deux versions (image hors zone haute ?)")

    # ── 2. Structure : code-barre ────────────────────────────────────
    if old.has_barcode and not new.has_barcode:
        issues.append("Code-barre absent du nouveau document")
    elif new.has_barcode and not old.has_barcode:
        infos.append("Code-barre apparu dans la nouvelle version")

    # ── 3. Structure : tableau ───────────────────────────────────────
    if old.has_table and not new.has_table:
        issues.append("Tableau absent du nouveau document")

    # ── 4. Pages ─────────────────────────────────────────────────────
    page_diff = old.page_count - new.page_count
    if page_diff > CONFIG["page_reduction_warning"]:
        infos.append(f"Pages réduites : {old.page_count} → {new.page_count} (-{page_diff})")
    elif new.page_count > old.page_count:
        infos.append(f"Pages augmentées : {old.page_count} → {new.page_count} (+{new.page_count - old.page_count})")

    # ── 5. Mots-clés obligatoires ────────────────────────────────────
    ratio_old = len(old.keywords_found) / max(len(CONFIG["required_keywords"]), 1)
    ratio_new = len(new.keywords_found) / max(len(CONFIG["required_keywords"]), 1)
    if ratio_new < CONFIG["required_keywords_threshold"]:
        missing = ", ".join(new.keywords_missing)
        issues.append(f"Mots-clés manquants dans le nouveau : {missing}")

    # ── 6. Similarité contenu ────────────────────────────────────────
    sim = text_similarity(old.full_text, new.full_text)
    result.similarity = round(sim, 3)
    if sim < CONFIG["content_similarity_threshold"]:
        issues.append(
            f"Contenu très différent (similarité {sim:.0%}) — vérification manuelle conseillée"
        )
    elif sim < 0.70:
        infos.append(f"Contenu partiellement modifié (similarité {sim:.0%})")
    else:
        infos.append(f"Contenu conservé (similarité {sim:.0%})")

    # ── Statut final ─────────────────────────────────────────────────
    result.issues = issues
    result.infos = infos
    if issues:
        result.status = "WARNING"
    else:
        result.status = "OK"

    return result


# ─────────────────────────────────────────────
# Appairage des fichiers
# ─────────────────────────────────────────────
def pair_files(old_dir: Path, new_dir: Path):
    """Retourne liste de (nom, old_path, new_path, missing_side)."""
    old_files = {f.name: f for f in old_dir.glob("*.pdf")}
    new_files = {f.name: f for f in new_dir.glob("*.pdf")}

    all_names = sorted(set(old_files) | set(new_files))
    pairs = []
    for name in all_names:
        o = str(old_files[name]) if name in old_files else None
        n = str(new_files[name]) if name in new_files else None
        pairs.append((name, o, n))
    return pairs


# ─────────────────────────────────────────────
# Génération du rapport HTML
# ─────────────────────────────────────────────
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rapport de comparaison BL</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=IBM+Plex+Sans:wght@300;400;600;700&display=swap');

  :root {
    --bg: #0f1117;
    --surface: #181c26;
    --surface2: #1e2333;
    --border: #2a2f42;
    --text: #e2e6f0;
    --muted: #7a8099;
    --ok: #22c55e;
    --warn: #f59e0b;
    --error: #ef4444;
    --missing: #8b5cf6;
    --accent: #3b82f6;
    --mono: 'IBM Plex Mono', monospace;
    --sans: 'IBM Plex Sans', sans-serif;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }

  body {
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    min-height: 100vh;
  }

  header {
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 24px 40px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }

  header h1 {
    font-size: 20px;
    font-weight: 700;
    letter-spacing: -0.3px;
  }

  header .meta {
    color: var(--muted);
    font-family: var(--mono);
    font-size: 12px;
  }

  .stats-bar {
    background: var(--surface2);
    border-bottom: 1px solid var(--border);
    padding: 16px 40px;
    display: flex;
    gap: 32px;
    align-items: center;
    flex-wrap: wrap;
  }

  .stat {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .stat .val {
    font-family: var(--mono);
    font-size: 22px;
    font-weight: 600;
  }

  .stat .lbl {
    font-size: 11px;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }

  .stat.ok .val { color: var(--ok); }
  .stat.warn .val { color: var(--warn); }
  .stat.err .val { color: var(--error); }
  .stat.miss .val { color: var(--missing); }
  .stat.total .val { color: var(--accent); }

  .filters {
    padding: 16px 40px;
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
    align-items: center;
  }

  .filters label {
    color: var(--muted);
    font-size: 12px;
    margin-right: 4px;
  }

  .filter-btn {
    background: var(--surface);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 5px 12px;
    border-radius: 4px;
    cursor: pointer;
    font-size: 12px;
    font-family: var(--sans);
    transition: background 0.15s, border-color 0.15s;
  }

  .filter-btn:hover, .filter-btn.active {
    background: var(--surface2);
    border-color: var(--accent);
  }

  .search-box {
    background: var(--surface);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 5px 12px;
    border-radius: 4px;
    font-size: 13px;
    font-family: var(--mono);
    width: 220px;
    outline: none;
    margin-left: auto;
  }

  .search-box:focus { border-color: var(--accent); }

  main {
    padding: 0 40px 60px;
  }

  table {
    width: 100%;
    border-collapse: collapse;
    margin-top: 8px;
  }

  thead th {
    background: var(--surface);
    border-bottom: 2px solid var(--border);
    padding: 10px 12px;
    text-align: left;
    font-size: 11px;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.5px;
    font-weight: 600;
    cursor: pointer;
    user-select: none;
  }

  thead th:hover { color: var(--text); }

  tbody tr {
    border-bottom: 1px solid var(--border);
    transition: background 0.1s;
    cursor: pointer;
  }

  tbody tr:hover { background: var(--surface); }

  tbody tr.row-ok { border-left: 3px solid var(--ok); }
  tbody tr.row-warn { border-left: 3px solid var(--warn); }
  tbody tr.row-error { border-left: 3px solid var(--error); }
  tbody tr.row-missing { border-left: 3px solid var(--missing); }

  td {
    padding: 10px 12px;
    vertical-align: top;
  }

  .badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 3px;
    font-size: 11px;
    font-weight: 600;
    font-family: var(--mono);
    text-transform: uppercase;
    letter-spacing: 0.3px;
  }

  .badge-ok { background: rgba(34,197,94,0.15); color: var(--ok); }
  .badge-warning { background: rgba(245,158,11,0.15); color: var(--warn); }
  .badge-error { background: rgba(239,68,68,0.15); color: var(--error); }
  .badge-missing { background: rgba(139,92,246,0.15); color: var(--missing); }

  .check { display: inline-block; width: 18px; text-align: center; }
  .check.yes { color: var(--ok); }
  .check.no { color: var(--error); }
  .check.na { color: var(--muted); }

  .issues-list {
    list-style: none;
    padding: 0;
    font-size: 12px;
  }

  .issues-list li {
    padding: 2px 0;
    color: var(--warn);
  }

  .issues-list li::before { content: "⚠ "; }
  .issues-list li.info { color: var(--muted); }
  .issues-list li.info::before { content: "ℹ "; }

  .sim-bar {
    width: 80px;
    height: 6px;
    background: var(--border);
    border-radius: 3px;
    overflow: hidden;
    display: inline-block;
    vertical-align: middle;
    margin-right: 6px;
  }

  .sim-bar-fill {
    height: 100%;
    border-radius: 3px;
  }

  .fn {
    font-family: var(--mono);
    font-size: 12px;
    color: var(--accent);
  }

  .pages-diff {
    font-family: var(--mono);
    font-size: 12px;
  }

  .pages-less { color: var(--ok); }
  .pages-more { color: var(--warn); }
  .pages-eq { color: var(--muted); }

  .detail-row {
    display: none;
    background: var(--surface) !important;
  }

  .detail-row.open { display: table-row; }

  .detail-inner {
    padding: 12px 24px;
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 16px;
  }

  .detail-side h4 {
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: var(--muted);
    margin-bottom: 6px;
  }

  .detail-path {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    word-break: break-all;
    margin-bottom: 8px;
  }

  .tag {
    display: inline-block;
    margin: 2px;
    padding: 2px 6px;
    border-radius: 3px;
    font-size: 11px;
    background: var(--surface2);
    border: 1px solid var(--border);
  }

  .tag.present { border-color: var(--ok); color: var(--ok); }
  .tag.absent { border-color: var(--error); color: var(--error); }

  .no-results {
    text-align: center;
    padding: 60px;
    color: var(--muted);
    font-size: 15px;
  }

</style>
</head>
<body>

<header>
  <h1>📋 Comparaison Bons de Livraison</h1>
  <div class="meta">Généré le __DATE__ · __TOTAL__ paires analysées</div>
</header>

<div class="stats-bar">
  <div class="stat total"><span class="val">__TOTAL__</span><span class="lbl">Total</span></div>
  <div class="stat ok"><span class="val">__N_OK__</span><span class="lbl">✓ Conformes</span></div>
  <div class="stat warn"><span class="val">__N_WARN__</span><span class="lbl">⚠ Avertissements</span></div>
  <div class="stat err"><span class="val">__N_ERR__</span><span class="lbl">✗ Erreurs</span></div>
  <div class="stat miss"><span class="val">__N_MISS__</span><span class="lbl">○ Manquants</span></div>
</div>

<div class="filters">
  <label>Filtrer :</label>
  <button class="filter-btn active" onclick="setFilter('ALL', this)">Tous</button>
  <button class="filter-btn" onclick="setFilter('OK', this)">✓ OK</button>
  <button class="filter-btn" onclick="setFilter('WARNING', this)">⚠ Avertissements</button>
  <button class="filter-btn" onclick="setFilter('ERROR', this)">✗ Erreurs</button>
  <button class="filter-btn" onclick="setFilter('MISSING', this)">○ Manquants</button>
  <input class="search-box" type="text" id="search" placeholder="Rechercher un fichier…" oninput="applyFilters()">
</div>

<main>
<table id="main-table">
  <thead>
    <tr>
      <th onclick="sortTable(0)">Fichier ↕</th>
      <th onclick="sortTable(1)">Statut ↕</th>
      <th>Logo</th>
      <th>Code-barre</th>
      <th>Tableau</th>
      <th onclick="sortTable(5)">Pages ↕</th>
      <th onclick="sortTable(6)">Similarité ↕</th>
      <th>Observations</th>
    </tr>
  </thead>
  <tbody id="tbody">
__ROWS__
  </tbody>
</table>
<div id="no-results" class="no-results" style="display:none">Aucun résultat pour ce filtre.</div>
</main>

<script>
const rows = document.querySelectorAll('tr.data-row');
const detailRows = document.querySelectorAll('tr.detail-row');
let currentFilter = 'ALL';

rows.forEach((row, i) => {
  row.addEventListener('click', () => {
    const dr = document.getElementById('detail-' + i);
    if (dr) dr.classList.toggle('open');
  });
});

function setFilter(f, btn) {
  currentFilter = f;
  document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}

function applyFilters() {
  const q = document.getElementById('search').value.toLowerCase();
  let visible = 0;
  rows.forEach((row, i) => {
    const status = row.dataset.status;
    const name = row.dataset.name.toLowerCase();
    const matchFilter = currentFilter === 'ALL' || status === currentFilter;
    const matchSearch = !q || name.includes(q);
    const show = matchFilter && matchSearch;
    row.style.display = show ? '' : 'none';
    const dr = document.getElementById('detail-' + i);
    if (dr) dr.style.display = show ? '' : 'none';
    if (show) visible++;
  });
  document.getElementById('no-results').style.display = visible === 0 ? 'block' : 'none';
}

function sortTable(col) {
  const tbody = document.getElementById('tbody');
  const pairs = [];
  rows.forEach((row, i) => {
    const dr = document.getElementById('detail-' + i);
    pairs.push([row, dr]);
  });
  const dir = tbody.dataset.sortDir === 'asc' ? 'desc' : 'asc';
  tbody.dataset.sortDir = dir;
  pairs.sort((a, b) => {
    const va = a[0].children[col]?.textContent.trim() || '';
    const vb = b[0].children[col]?.textContent.trim() || '';
    const na = parseFloat(va), nb = parseFloat(vb);
    if (!isNaN(na) && !isNaN(nb)) return dir === 'asc' ? na - nb : nb - na;
    return dir === 'asc' ? va.localeCompare(vb) : vb.localeCompare(va);
  });
  pairs.forEach(([r, d]) => {
    tbody.appendChild(r);
    if (d) tbody.appendChild(d);
  });
}
</script>
</body>
</html>
"""

def sim_color(sim: float) -> str:
    if sim >= 0.7:
        return "#22c55e"
    elif sim >= 0.45:
        return "#f59e0b"
    return "#ef4444"


def check_icon(val: Optional[bool], old_val: Optional[bool] = None) -> str:
    if val is None:
        return '<span class="check na">—</span>'
    if val:
        return '<span class="check yes">✓</span>'
    # Si l'ancien avait le truc mais le nouveau non → rouge
    if old_val:
        return '<span class="check no">✗</span>'
    return '<span class="check na">—</span>'


def build_html_rows(results: list[CompareResult]) -> str:
    rows_html = []
    for i, r in enumerate(results):
        status_class = f"row-{r.status.lower()}"
        badge_class = f"badge-{r.status.lower()}"
        badge_label = {"OK": "✓ OK", "WARNING": "⚠ Alerte", "ERROR": "✗ Erreur", "MISSING": "○ Manquant"}[r.status]

        if r.status == "MISSING":
            # Fichier présent d'un seul côté
            side = "nouveau manquant" if r.old_path and not r.new_path else "ancien manquant"
            row = f"""
    <tr class="data-row {status_class}" data-status="{r.status}" data-name="{r.name}">
      <td class="fn">{r.name}</td>
      <td><span class="badge {badge_class}">{badge_label}</span></td>
      <td colspan="6" style="color:var(--muted);font-size:12px">Fichier {side} dans le dossier correspondant</td>
    </tr>"""
            rows_html.append(row)
            rows_html.append(f'<tr class="detail-row" id="detail-{i}"><td colspan="8"></td></tr>')
            continue

        # Indicateurs structurels
        old_logo = r.old.has_logo if r.old else None
        new_logo = r.new.has_logo if r.new else None
        old_bc = r.old.has_barcode if r.old else None
        new_bc = r.new.has_barcode if r.new else None
        old_tbl = r.old.has_table if r.old else None
        new_tbl = r.new.has_table if r.new else None

        logo_html = check_icon(new_logo, old_logo)
        bc_html = check_icon(new_bc, old_bc)
        tbl_html = check_icon(new_tbl, old_tbl)

        # Pages
        op = r.old.page_count if r.old else "?"
        np_ = r.new.page_count if r.new else "?"
        if isinstance(op, int) and isinstance(np_, int):
            diff = np_ - op
            if diff < 0:
                pages_html = f'<span class="pages-diff pages-less">{op}→{np_} ({diff})</span>'
            elif diff > 0:
                pages_html = f'<span class="pages-diff pages-more">{op}→{np_} (+{diff})</span>'
            else:
                pages_html = f'<span class="pages-diff pages-eq">{op}={np_}</span>'
        else:
            pages_html = f'{op}→{np_}'

        # Similarité
        sc = sim_color(r.similarity)
        sim_pct = int(r.similarity * 100)
        sim_html = f'<span class="sim-bar"><span class="sim-bar-fill" style="width:{sim_pct}%;background:{sc}"></span></span><span style="color:{sc};font-family:var(--mono);font-size:12px">{sim_pct}%</span>'

        # Observations
        obs_html = '<ul class="issues-list">'
        for iss in r.issues:
            obs_html += f'<li>{iss}</li>'
        for inf in r.infos:
            obs_html += f'<li class="info">{inf}</li>'
        obs_html += '</ul>'

        row = f"""
    <tr class="data-row {status_class}" data-status="{r.status}" data-name="{r.name}">
      <td class="fn">{r.name}</td>
      <td><span class="badge {badge_class}">{badge_label}</span></td>
      <td>{logo_html}</td>
      <td>{bc_html}</td>
      <td>{tbl_html}</td>
      <td>{pages_html}</td>
      <td>{sim_html}</td>
      <td>{obs_html}</td>
    </tr>"""

        # Ligne de détail (expandable)
        def kw_tags(doc):
            if not doc:
                return "—"
            tags = ""
            for k in doc.keywords_found:
                tags += f'<span class="tag present">{k}</span>'
            for k in doc.keywords_missing:
                tags += f'<span class="tag absent">{k}</span>'
            return tags or "—"

        detail = f"""
    <tr class="detail-row" id="detail-{i}">
      <td colspan="8">
        <div class="detail-inner">
          <div class="detail-side">
            <h4>Ancien</h4>
            <div class="detail-path">{r.old_path}</div>
            <div>Logo: {'✓' if old_logo else '✗'} &nbsp; Code-barre: {'✓' if old_bc else '✗'} &nbsp; Tableau: {'✓' if old_tbl else '✗'} &nbsp; Pages: {op}</div>
            <div style="margin-top:6px">Mots-clés : {kw_tags(r.old)}</div>
          </div>
          <div class="detail-side">
            <h4>Nouveau</h4>
            <div class="detail-path">{r.new_path}</div>
            <div>Logo: {'✓' if new_logo else '✗'} &nbsp; Code-barre: {'✓' if new_bc else '✗'} &nbsp; Tableau: {'✓' if new_tbl else '✗'} &nbsp; Pages: {np_}</div>
            <div style="margin-top:6px">Mots-clés : {kw_tags(r.new)}</div>
          </div>
        </div>
      </td>
    </tr>"""

        rows_html.append(row)
        rows_html.append(detail)

    return "\n".join(rows_html)


def build_report(results: list[CompareResult], out_path: str):
    n_ok = sum(1 for r in results if r.status == "OK")
    n_warn = sum(1 for r in results if r.status == "WARNING")
    n_err = sum(1 for r in results if r.status == "ERROR")
    n_miss = sum(1 for r in results if r.status == "MISSING")
    total = len(results)

    rows_html = build_html_rows(results)
    date_str = datetime.now().strftime("%d/%m/%Y %H:%M")

    html = HTML_TEMPLATE
    html = html.replace("__DATE__", date_str)
    html = html.replace("__TOTAL__", str(total))
    html = html.replace("__N_OK__", str(n_ok))
    html = html.replace("__N_WARN__", str(n_warn))
    html = html.replace("__N_ERR__", str(n_err))
    html = html.replace("__N_MISS__", str(n_miss))
    html = html.replace("__ROWS__", rows_html)

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)


# ─────────────────────────────────────────────
# Point d'entrée
# ─────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Comparateur de Bons de Livraison PDF (ancien vs nouveau)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exemples :
  python compare_bl.py --old ./anciens/ --new ./nouveaux/
  python compare_bl.py --old ./anciens/ --new ./nouveaux/ --out mon_rapport.html
  python compare_bl.py --old ./anciens/ --new ./nouveaux/ --workers 8
        """
    )
    parser.add_argument("--old", required=True, help="Dossier des anciens PDFs")
    parser.add_argument("--new", required=True, help="Dossier des nouveaux PDFs")
    parser.add_argument("--out", default="rapport_comparaison.html", help="Fichier HTML de sortie")
    parser.add_argument("--workers", type=int, default=4, help="Nombre de workers parallèles (défaut: 4)")
    parser.add_argument("--json", help="Exporter aussi les résultats en JSON (optionnel)")
    args = parser.parse_args()

    old_dir = Path(args.old)
    new_dir = Path(args.new)

    if not old_dir.is_dir():
        sys.exit(f"❌ Dossier introuvable : {old_dir}")
    if not new_dir.is_dir():
        sys.exit(f"❌ Dossier introuvable : {new_dir}")

    pairs = pair_files(old_dir, new_dir)
    if not pairs:
        sys.exit("❌ Aucun fichier PDF trouvé dans les dossiers spécifiés.")

    print(f"📂 {len(pairs)} paires à comparer…")

    # Traitement parallèle
    from concurrent.futures import ThreadPoolExecutor, as_completed
    results = []

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {}
        for name, old_path, new_path in pairs:
            if old_path is None:
                r = CompareResult(name=name, old_path="", new_path=new_path or "", status="MISSING")
                r.issues.append("Fichier absent du dossier ANCIEN")
                results.append(r)
                continue
            if new_path is None:
                r = CompareResult(name=name, old_path=old_path, new_path="", status="MISSING")
                r.issues.append("Fichier absent du dossier NOUVEAU")
                results.append(r)
                continue
            futures[executor.submit(compare_pair, name, old_path, new_path)] = name

        done = 0
        total_futures = len(futures)
        for future in as_completed(futures):
            done += 1
            try:
                res = future.result()
                results.append(res)
                icon = {"OK": "✓", "WARNING": "⚠", "ERROR": "✗", "MISSING": "○"}[res.status]
                print(f"  [{done}/{total_futures}] {icon} {res.name}")
            except Exception as e:
                name = futures[future]
                print(f"  [{done}/{total_futures}] ✗ {name} — EXCEPTION: {e}")

    # Tri par nom pour le rapport
    results.sort(key=lambda r: r.name)

    print(f"\n📊 Génération du rapport : {args.out}")
    build_report(results, args.out)

    # Export JSON optionnel
    if args.json:
        data = []
        for r in results:
            data.append({
                "name": r.name,
                "status": r.status,
                "similarity": r.similarity,
                "issues": r.issues,
                "infos": r.infos,
                "old_pages": r.old.page_count if r.old else None,
                "new_pages": r.new.page_count if r.new else None,
                "has_logo": r.new.has_logo if r.new else None,
                "has_barcode": r.new.has_barcode if r.new else None,
                "has_table": r.new.has_table if r.new else None,
            })
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"📄 JSON exporté : {args.json}")

    # Résumé
    n_ok = sum(1 for r in results if r.status == "OK")
    n_warn = sum(1 for r in results if r.status == "WARNING")
    n_err = sum(1 for r in results if r.status == "ERROR")
    n_miss = sum(1 for r in results if r.status == "MISSING")
    print(f"\n✅ Terminé — {len(results)} documents")
    print(f"   ✓ OK          : {n_ok}")
    print(f"   ⚠ Avertissem. : {n_warn}")
    print(f"   ✗ Erreurs     : {n_err}")
    print(f"   ○ Manquants   : {n_miss}")
    print(f"\n🌐 Ouvrez {args.out} dans votre navigateur")


if __name__ == "__main__":
    main()
