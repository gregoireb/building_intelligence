# TICKET 04 — Connector Base Class

## Objectif

Définir le contrat commun à tous les connecteurs. Ajouter une nouvelle source de données = implémenter une classe, rien d'autre ne change.

## Fichiers à créer

- `backend/pipeline/connectors/base.py`

## Dataclasses

- `Chunk` — unité textuelle avec `text`, `source_type`, `source_id`, `metadata`, `chunk_id` (hash)
- `ValidationReport` — `is_valid`, `errors`, `warnings`, `stats`
- `ExtractionResult` — `status`, `chunks`, `validation`, `error_message`

## Classes abstraites

```python
class DataConnector(ABC):
    def extract(self) -> dict: ...
    def validate(self, raw) -> ValidationReport: ...
    def to_chunks(self, raw) -> list[Chunk]: ...
    def run(self) -> ExtractionResult: ...  # orchestrate les 3

class FileConnector(DataConnector):
    # mixin pour les connecteurs fichier
    def _assert_exists(self): ...
```

## Documentation

- Docstring de classe expliquant le pattern et comment l'étendre
- Docstring sur chaque méthode abstraite avec ce qu'elle doit retourner
- Exemple dans le docstring de `DataConnector` montrant comment créer un nouveau connecteur

## Test

Pas de test — classe abstraite non instanciable. Les connecteurs concrets sont testés dans leurs tickets respectifs.

## Commit

```
feat: abstract DataConnector base class
```
