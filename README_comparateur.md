py compare_bl.py --old anciens/ --new nouveaux/

# Comparateur de Bons de Livraison PDF
## compare_bl.py

Outil de comparaison intelligente entre anciens et nouveaux BL.  
Fonctionne **100% en local**, sans cloud, sans abonnement.

---

## Installation (une seule fois)

```bash
pip install pdfplumber reportlab
```

> Python 3.9+ requis. Testé Windows / macOS / Linux.

---

## Utilisation

```bash
python compare_bl.py --old dossier_anciens/ --new dossier_nouveaux/
```

Le rapport `rapport_comparaison.html` s'ouvre dans n'importe quel navigateur.

### Options complètes

| Option | Défaut | Description |
|--------|--------|-------------|
| `--old` | *(requis)* | Dossier des anciens PDFs |
| `--new` | *(requis)* | Dossier des nouveaux PDFs |
| `--out` | `rapport_comparaison.html` | Nom du rapport HTML |
| `--workers` | `4` | Nbre de workers parallèles (augmentez sur bon PC) |
| `--json` | *(désactivé)* | Exporter aussi un fichier JSON |

```bash
# Exemple sur 500 documents, 8 workers
python compare_bl.py --old ./anciens/ --new ./nouveaux/ --workers 8 --out rapport.html
```

---

## Ce que le comparateur vérifie

| Contrôle | Description |
|----------|-------------|
| **Logo** | Image détectée dans le 1/5 supérieur de la page |
| **Code-barre** | Séquence numérique 8-20 chiffres détectée |
| **Tableau** | Tableau pdfplumber OU mots-clés (Qté, Référence, P.U…) |
| **Pages** | Nombre de pages (moins = OK si contenu conservé) |
| **Mots-clés** | Présence des termes métier obligatoires |
| **Similarité** | Jaccard sur tokens : est-ce que l'info est conservée ? |

### Statuts

- ✅ **OK** — tout conforme
- ⚠ **WARNING** — anomalie détectée, vérification conseillée
- ✗ **ERROR** — PDF illisible
- ○ **MISSING** — fichier absent d'un côté

---

## Appairage des fichiers

Les fichiers sont appairés **par nom de fichier**.  
`BL_1001.pdf` dans anciens ↔ `BL_1001.pdf` dans nouveaux.

Si vos noms diffèrent entre ancien et nouveau, renommez préalablement  
ou créez un CSV de correspondance (évolution future).

---

## Adapter à votre contexte

Ouvrez `compare_bl.py` et modifiez le bloc `CONFIG` en haut du fichier :

```python
CONFIG = {
    # Mots-clés qui signalent un tableau (insensible à la casse)
    "table_keywords": ["qté", "quantité", "désignation", "référence", ...],

    # Mots-clés obligatoires dans chaque BL
    "required_keywords": ["bon de livraison", "client", "commande", ...],

    # Seuil : 60% des mots-clés doivent être présents
    "required_keywords_threshold": 0.6,

    # En dessous de ce score de similarité → WARNING
    "content_similarity_threshold": 0.45,

    # Zone logo : 1/5 supérieur de la page
    "logo_zone_ratio": 0.20,
}
```

---

## Performance indicative

| Volume | Workers | Temps estimé |
|--------|---------|--------------|
| 100 docs | 4 | ~30s |
| 500 docs | 8 | ~2-3 min |
| 1000 docs | 8 | ~5-6 min |

*(dépend de la taille des PDFs et de votre machine)*
