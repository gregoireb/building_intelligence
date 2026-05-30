# TICKET 07 — CSV Connector

## Objectif

Ingérer des données tabulaires contextuelles (GHSL, cadastre, exports custom) et les convertir en chunks enrichis.

## Fichiers à créer

- `backend/pipeline/connectors/csv_connector.py`

## Classes

### `CSVConnector` (générique)

- `column_map` — renommage colonnes à l'ingestion
- `required_columns` — validation schema
- `delimiter` — configurable
- `max_rows` — optionnel pour les gros fichiers
- Coercion numérique automatique (str → int/float si possible)

### `GHSLConnector(CSVConnector)` (subclass)

Mapping colonnes GHSL EU Building Stock :
```python
{
    "GID": "building_id",
    "YEAR_BUILT": "year_built",
    "FLOOR_AREA": "floor_area_m2",
    "HEIGHT": "height_m",
    "USE_TYPE": "use_type",
    "COUNTRY": "country",
    "LATITUDE": "latitude",
    "LONGITUDE": "longitude",
}
```

Chunk généré : phrase naturelle décrivant le bâtiment depuis les colonnes.

## Documentation

- Docstring classe `CSVConnector` avec exemple de `column_map`
- Commentaire sur l'extensibilité — ajouter une source CSV = subclasser
- Lien vers la source GHSL dans le docstring de `GHSLConnector`

## Test

`tests/unit/test_csv_connector.py` — fixture CSV en mémoire, vérifie le renommage, la coercion numérique et la validation des colonnes requises.

## Commit

```
feat: CSV connector with GHSL subclass
```
