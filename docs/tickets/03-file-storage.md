# TICKET 03 — File Storage

## Objectif

Gérer la persistence locale des fichiers uploadés. Chaque projet a son dossier. En prod ce module serait remplacé par S3 — un seul endroit à changer.

## Fichiers à créer

- `backend/core/storage.py`

## Structure sur disque

```
data/
└── projects/
    └── {project_id}/
        └── files/
            ├── rapport_2022.pdf
            ├── modele.ifc
            └── contexte.csv
```

## Fonctions à exposer

- `save_file(project_id, filename, content) -> Path` — sauvegarde et retourne le chemin
- `get_file_path(project_id, filename) -> Path` — retourne le chemin d'un fichier
- `list_files(project_id) -> list[Path]` — liste les fichiers d'un projet
- `delete_file(project_id, filename)` — supprime un fichier
- `detect_file_type(path) -> SourceType` — PDF / IFC / CSV par extension + magic bytes

## Documentation

Docstring sur chaque fonction. Commentaire expliquant pourquoi on sépare storage de la DB.

## Test

`tests/unit/test_storage.py` — vérifie save/get/list/delete et la détection de type.

## Commit

```
feat: local file storage module
```
