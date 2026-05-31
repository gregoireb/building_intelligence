# TICKET 16 — Projects UI

## Objectif

Interface de gestion des projets/dossiers bâtiments : liste, création, upload de fichiers, statut du pipeline.

## Fichiers à créer

- `frontend/src/pages/Projects.tsx` — liste des projets
- `frontend/src/pages/ProjectDetail.tsx` — détail projet + tabs
- `frontend/src/components/FileList/FileList.tsx` — liste fichiers + statuts
- `frontend/src/components/FileList/FileUpload.tsx` — drag & drop upload

## Page `Projects.tsx`

- Liste des projets existants (cards)
- Bouton "Nouveau projet" → modal avec nom, description, adresse
- Click sur un projet → `ProjectDetail`

## Page `ProjectDetail.tsx`

Tabs :
- **Fichiers** — liste des fichiers uploadés + statut pipeline (pending / running / success / failed)
- **Chat** — (composant ticket 17)
- **Carbone** — (composant ticket 18)

## `FileUpload.tsx`

- Drag & drop ou click to browse
- Accepte `.pdf`, `.ifc`, `.csv`
- Progress bar pendant l'upload
- Polling statut pipeline toutes les 2s jusqu'à `success` ou `failed`
- Affiche nb chunks extraits une fois terminé

## `FileList.tsx`

- Tableau : nom fichier, type, statut (badge coloré), date, nb chunks
- Bouton supprimer par fichier

## Documentation

- Commentaire dans `FileUpload.tsx` sur le polling et pourquoi (pipeline async)

## Test

Pas de test — vérifié manuellement avec le seed script du ticket 14.

## Commit

```
feat: projects list and file management UI
```
