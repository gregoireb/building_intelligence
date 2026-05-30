# TICKET 05 — PDF Connector

## Objectif

Extraire du texte depuis des rapports d'inspection PDF — natifs ou scannés — et produire des chunks normalisés avec détection de défauts.

## Fichiers à créer

- `backend/pipeline/connectors/pdf_connector.py`

## Comportement

1. PyMuPDF extrait le texte natif page par page
2. Score qualité OCR calculé (ratio chars imprimables)
3. Si score < seuil → Tesseract sur image rasterisée
4. Sliding-window chunker (CHUNK_SIZE / CHUNK_OVERLAP depuis config)
5. Chaque chunk → détection défauts via taxonomie normalisée

## Taxonomie défauts

Mapping alias → label canonique :
- fissure, crack, lézard → `fissure`
- corrosion, rouille, rust → `corrosion`
- humidité, infiltration, moisissure → `humidite`
- spalling, écaillage, délaminage → `spalling`
- déformation, tassement, affaissement → `deformation`

## Metadata par chunk

```python
{
    "page": int,
    "chunk_index": int,
    "defects": list[str],      # labels normalisés détectés
    "ocr_fallback": bool,
    "quality_score": float,
}
```

## Documentation

- Docstring classe avec exemple d'utilisation
- Commentaire sur le choix du seuil OCR et comment le tuner
- Commentaire sur les limites (PDFs multi-colonnes, tableaux)

## Test

`tests/unit/test_pdf_connector.py` — fixture avec un PDF texte simple, vérifie que les chunks sont produits et que les défauts sont détectés.

## Commit

```
feat: PDF connector with OCR fallback and defect taxonomy
```
