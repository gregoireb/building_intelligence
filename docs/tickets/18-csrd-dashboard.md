# TICKET 18 — CSRD Carbon Dashboard

## Objectif

Visualiser l'empreinte carbone estimée du bâtiment depuis les données IFC. Indicateur ESRS E1-6 avec disclaimer clair sur les limites.

## Fichiers à créer

- `frontend/src/components/CarbonDashboard/CarbonDashboard.tsx`
- `frontend/src/components/CarbonDashboard/CarbonChart.tsx`

## `CarbonDashboard.tsx`

- Affiché dans le tab "Carbone" de `ProjectDetail`
- Si pas de fichier IFC ingéré → message "Uploadez un fichier IFC pour voir le bilan carbone"
- Sinon → total kgCO2e + graphique + disclaimer

## `CarbonChart.tsx`

Graphique barres horizontal :
- X : kgCO2e
- Y : matériau (béton, acier, bois, verre...)
- Couleur par matériau
- Librairie : `recharts` (légère, pas de dépendance lourde)

## Disclaimer (obligatoire, visible)

```
⚠️ Estimation indicative basée sur les facteurs génériques ICE Database v3.
Non certifiable sans DEP fournisseurs. Indicateur ESRS E1-6.
Scope couvert : A1-A3 (production matériaux).
```

## KPIs affichés

- Total kgCO2e
- Total tonnes CO2e
- Matériau le plus impactant
- Nb éléments IFC analysés

## Documentation

- Commentaire dans `CarbonDashboard.tsx` sur les limites et pourquoi le disclaimer est obligatoire

## Test

Pas de test — vérifié manuellement avec le projet de démo contenant un IFC.

## Commit

```
feat: CSRD carbon dashboard (ESRS E1-6)
```
