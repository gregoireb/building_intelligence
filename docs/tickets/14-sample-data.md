# TICKET 14 — Sample Data

## Objectif

Fournir des données d'exemple publiques et reproductibles pour la démo. Tout doit tourner sans fichiers externes.

## Fichiers à créer

- `data/samples/pdf/inspection_report_1.pdf` — rapport texte natif
- `data/samples/pdf/inspection_report_2.pdf` — rapport simulant un scanné (qualité dégradée)
- `data/samples/ifc/building_sample.ifc` — modèle IFC open source
- `data/samples/csv/ghsl_sample.csv` — 50 bâtiments synthétiques format GHSL
- `scripts/seed.py` — ingère tous les samples dans un projet de démo

## Contenu des PDFs synthétiques

**rapport_1** (texte natif) :
- Inspection d'un immeuble résidentiel R+4, Luxembourg
- Observations par étage : fissures en façade niveau 2, traces d'humidité cave, corrosion ferraillage apparent dalle niveau 3
- Recommandations et dates

**rapport_2** (simulé scanné) :
- Rapport de suivi 2 ans après
- Même bâtiment, évolution des désordres

## IFC

Utiliser un modèle IFC open source existant :
- **Schependomlaan** (buildingSMART) — `https://github.com/buildingSMART/Sample-Test-Files`
- Ou générer un IFC minimal avec IfcOpenShell si le téléchargement n'est pas possible

## CSV GHSL synthétique

50 lignes avec colonnes : `GID`, `YEAR_BUILT`, `FLOOR_AREA`, `HEIGHT`, `USE_TYPE`, `COUNTRY`, `LATITUDE`, `LONGITUDE`
Bâtiments fictifs mais réalistes (Luxembourg, Belgique, France).

## `scripts/seed.py`

```python
# Crée un projet "Résidence Les Acacias - Demo"
# Ingère les 3 types de fichiers
# Affiche le résumé (nb chunks, statut)
# uv run python scripts/seed.py
```

## Documentation

- `data/samples/README.md` — décrit chaque fichier, sa source, comment le reproduire

## Test

Pas de test — les samples sont validés par le test d'intégration du ticket 11.

## Commit

```
feat: synthetic sample data and seed script
```
