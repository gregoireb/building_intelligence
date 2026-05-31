# TICKET 06 — IFC Connector

## Objectif

Parser un fichier IFC/BIM pour extraire les éléments structurels, matériaux, quantités et calculer l'empreinte carbone A1-A3.

## Fichiers à créer

- `backend/pipeline/connectors/ifc_connector.py`

## Éléments extraits

Types IFC ciblés : `IfcWall`, `IfcSlab`, `IfcColumn`, `IfcBeam`, `IfcDoor`, `IfcWindow`, `IfcRoof`, `IfcStair`, `IfcFoundation`

Par élément :
- GUID, nom, description
- Étage (remonte l'arbre `ContainedInStructure`)
- Matériaux (via `IfcRelAssociatesMaterial`)
- Quantités (NetVolume, NetArea depuis `IfcElementQuantity`)
- Empreinte carbone estimée (volume × densité × facteur ICE)

## Calcul carbone

```
kgCO2e = volume_m3 × densité_kg/m3 × facteur_ICE_kgCO2e/kg
```

Facteurs depuis `config.ICE_FACTORS`. Densité générique 2400 kg/m³.
Résultats stockés dans `carbon_reports`.

## Metadata par chunk

```python
{
    "guid": str,
    "ifc_type": str,
    "storey": str,
    "materials": list[str],
    "volume_m3": float | None,
    "area_m2": float | None,
    "carbon_kgco2e": float,
}
```

## Documentation

- Docstring classe avec exemple d'utilisation
- Commentaire sur les limites du calcul carbone (facteurs génériques, pas certifiable)
- Commentaire sur les types IFC non couverts

## Test

`tests/unit/test_ifc_connector.py` — fixture avec un petit IFC synthétique, vérifie l'extraction des éléments et le calcul carbone sur un cas simple.

## Commit

```
feat: IFC connector with carbon estimation (ICE Database v3)
```
