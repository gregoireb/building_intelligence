"""IFC connector that extracts structural elements and their quantities.

It computes no carbon: the carbon module does, with the emission factors of the tenant
(`backend/modules/carbon/calculation.py`).

Example:
    ```python
    connector = IFCConnector("data/projects/42/files/model.ifc")
    result = connector.run()
    print(result.status, len(result.chunks))
    ```
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import ifcopenshell

from backend.core.types import SourceType
from backend.pipeline.connectors.base import Chunk, ExtractionResult, FileConnector, ValidationReport


class IFCConnector(FileConnector):
    """Connector for IFC/BIM models: elements, materials and quantities (volume, area, length, mass)."""

    source_type = SourceType.IFC

    SUPPORTED_IFC_TYPES: tuple[str, ...] = (
        "IfcWall",
        "IfcSlab",
        "IfcColumn",
        "IfcBeam",
        "IfcDoor",
        "IfcWindow",
        "IfcRoof",
        "IfcStair",
        "IfcFooting",
        "IfcFoundation",
    )

    def __init__(
        self,
        file_path: str | Path,
    ) -> None:
        """Initialize connector for a target IFC file path."""
        super().__init__(file_path=file_path)

    def extract(self) -> dict[str, Any]:
        """Extract structural IFC elements, materials and quantities.

        Returns:
            Dictionary with key `elements`, containing normalized extracted element records.

        Side effects:
            Reads and parses the IFC model from local disk.
        """
        self._assert_exists()
        model = ifcopenshell.open(str(self.file_path))
        elements: list[dict[str, Any]] = []

        for ifc_type in self.SUPPORTED_IFC_TYPES:
            try:
                typed_elements = model.by_type(ifc_type)
            except RuntimeError:
                # Some schemas (e.g. IFC4) do not define every optional type in this list.
                continue
            for element in typed_elements:
                guid = self._to_str(getattr(element, "GlobalId", None)) or f"{ifc_type}-{element.id()}"
                name = self._to_str(getattr(element, "Name", None))
                description = self._to_str(getattr(element, "Description", None))
                storey = self._extract_storey_name(element)
                materials = self._extract_material_names(element)
                quantities = self._extract_quantities(element)
                density_kg_m3 = self._extract_material_density(element)

                elements.append(
                    {
                        "guid": guid,
                        "ifc_type": ifc_type,
                        "name": name,
                        "description": description,
                        "storey": storey,
                        "materials": materials,
                        **quantities,
                        "density_kg_m3": density_kg_m3,
                    }
                )

        return {"elements": elements}

    def validate(self, raw: dict[str, Any]) -> ValidationReport:
        """Validate extraction output and warn on missing quantitative fields.

        Parameters:
            raw: Payload produced by `extract`.

        Returns:
            Validation report with extraction stats and quality warnings.
        """
        records = raw.get("elements", [])
        if not records:
            return ValidationReport(
                is_valid=False,
                errors=["No supported IFC elements were extracted."],
                warnings=[],
                stats={"elements": 0},
            )

        missing_volume = sum(1 for row in records if row.get("volume_m3") is None)
        missing_material = sum(1 for row in records if not row.get("materials"))

        warnings: list[str] = []
        if missing_volume:
            warnings.append(f"{missing_volume} element(s) have no NetVolume quantity.")
        if missing_material:
            warnings.append(f"{missing_material} element(s) have no material association.")

        return ValidationReport(
            is_valid=True,
            errors=[],
            warnings=warnings,
            stats={
                "elements": len(records),
                "missing_volume": missing_volume,
                "missing_material": missing_material,
            },
        )

    def to_chunks(self, raw: dict[str, Any]) -> list[Chunk]:
        """Convert extracted IFC records into normalized text chunks.

        Parameters:
            raw: Payload produced by `extract`.

        Returns:
            Chunk list with element metadata for retrieval and analytics.
        """
        chunks: list[Chunk] = []
        for record in raw.get("elements", []):
            materials = record.get("materials", [])
            materials_text = ", ".join(materials) if materials else "unknown material"
            storey_text = record.get("storey") or "unknown storey"
            volume_text = (
                f"{record['volume_m3']:.3f} m3" if record.get("volume_m3") is not None else "unknown volume"
            )
            area_text = f"{record['area_m2']:.3f} m2" if record.get("area_m2") is not None else "unknown area"
            extra = ""
            if record.get("length_m") is not None:
                extra += f", length {record['length_m']:.3f} m"
            if record.get("mass_kg") is not None:
                extra += f", mass {record['mass_kg']:.1f} kg"
            text = (
                f"{record['ifc_type']} '{record.get('name') or record['guid']}' on {storey_text}. "
                f"Materials: {materials_text}. "
                f"Quantities: volume {volume_text}, area {area_text}{extra}."
            )
            metadata = {
                "guid": record["guid"],
                "ifc_type": record["ifc_type"],
                "storey": record.get("storey"),
                "materials": materials,
                "volume_m3": record.get("volume_m3"),
                "area_m2": record.get("area_m2"),
                "length_m": record.get("length_m"),
                "mass_kg": record.get("mass_kg"),
                "density_kg_m3": record.get("density_kg_m3"),
            }
            chunks.append(
                Chunk(
                    text=text,
                    source_type=self.source_type,
                    source_id=record["guid"],
                    metadata=metadata,
                )
            )
        return chunks

    def run(self) -> ExtractionResult:
        """Run extraction pipeline via base orchestration."""
        return super().run()

    def _extract_storey_name(self, element: Any) -> str | None:
        """Extract storey name through ContainedInStructure relationships."""
        for relation in list(getattr(element, "ContainedInStructure", []) or []):
            structure = getattr(relation, "RelatingStructure", None)
            if structure is not None and structure.is_a("IfcBuildingStorey"):
                return self._to_str(getattr(structure, "Name", None))
        return None

    def _extract_material_names(self, element: Any) -> list[str]:
        """Extract material names from material association relationships."""
        material_names: list[str] = []

        for association in list(getattr(element, "HasAssociations", []) or []):
            if association is None or not association.is_a("IfcRelAssociatesMaterial"):
                continue
            related = getattr(association, "RelatingMaterial", None)
            material_names.extend(self._material_names_from_entity(related))

        return self._unique(material_names)

    def _material_names_from_entity(self, material: Any) -> list[str]:
        """Recursively extract material names from IFC material select variants."""
        if material is None:
            return []

        if material.is_a("IfcMaterial"):
            return self._unique([self._to_str(getattr(material, "Name", None))])

        if material.is_a("IfcMaterialList"):
            names = []
            for item in list(getattr(material, "Materials", []) or []):
                names.extend(self._material_names_from_entity(item))
            return self._unique(names)

        if material.is_a("IfcMaterialLayerSetUsage"):
            return self._material_names_from_entity(getattr(material, "ForLayerSet", None))

        if material.is_a("IfcMaterialLayerSet"):
            names = []
            for layer in list(getattr(material, "MaterialLayers", []) or []):
                names.extend(self._material_names_from_entity(getattr(layer, "Material", None)))
            return self._unique(names)

        if material.is_a("IfcMaterialConstituentSet"):
            names = []
            for constituent in list(getattr(material, "MaterialConstituents", []) or []):
                names.extend(self._material_names_from_entity(getattr(constituent, "Material", None)))
            return self._unique(names)

        if material.is_a("IfcMaterialProfileSetUsage"):
            return self._material_names_from_entity(getattr(material, "ForProfileSet", None))

        if material.is_a("IfcMaterialProfileSet"):
            names = []
            for profile in list(getattr(material, "MaterialProfiles", []) or []):
                names.extend(self._material_names_from_entity(getattr(profile, "Material", None)))
            return self._unique(names)

        name = self._to_str(getattr(material, "Name", None))
        return [name] if name else []

    # IfcQuantity type -> (output key, value attribute, required word in the quantity name)
    _QUANTITY_KINDS: dict[str, tuple[str, str, str]] = {
        "IfcQuantityVolume": ("volume_m3", "VolumeValue", ""),
        "IfcQuantityArea": ("area_m2", "AreaValue", ""),
        "IfcQuantityLength": ("length_m", "LengthValue", "length"),
        "IfcQuantityWeight": ("mass_kg", "WeightValue", ""),
    }

    def _extract_quantities(self, element: Any) -> dict[str, float | None]:
        """Volume, area, length and mass from IfcElementQuantity relations.

        For each kind the first net quantity wins (name containing "net"), else the first one.
        """
        found: dict[str, dict[str, float]] = {key: {} for key, _attr, _word in self._QUANTITY_KINDS.values()}

        for definition_relation in list(getattr(element, "IsDefinedBy", []) or []):
            if definition_relation is None or not definition_relation.is_a("IfcRelDefinesByProperties"):
                continue
            quantity_set = getattr(definition_relation, "RelatingPropertyDefinition", None)
            if quantity_set is None or not quantity_set.is_a("IfcElementQuantity"):
                continue

            for quantity in list(getattr(quantity_set, "Quantities", []) or []):
                kind = self._QUANTITY_KINDS.get(quantity.is_a())
                if kind is None:
                    continue
                key, attribute, word = kind
                quantity_name = (self._to_str(getattr(quantity, "Name", None)) or "").lower()
                value = getattr(quantity, attribute, None)
                if value is None or (word and word not in quantity_name):
                    continue
                rank = "net" if "net" in quantity_name else "other"
                found[key].setdefault(rank, float(value))

        return {key: values.get("net", values.get("other")) for key, values in found.items()}

    def _extract_material_density(self, element: Any) -> float | None:
        """MassDensity (kg/m3) of the element's first material when the model declares it (IFC4)."""
        for association in list(getattr(element, "HasAssociations", []) or []):
            if association is None or not association.is_a("IfcRelAssociatesMaterial"):
                continue
            for material in self._materials_from_entity(getattr(association, "RelatingMaterial", None)):
                for properties in list(getattr(material, "HasProperties", []) or []):
                    for prop in list(getattr(properties, "Properties", []) or []):
                        if (self._to_str(getattr(prop, "Name", None)) or "").lower() != "massdensity":
                            continue
                        nominal = getattr(prop, "NominalValue", None)
                        value = getattr(nominal, "wrappedValue", None)
                        if isinstance(value, (int, float)) and value > 0:
                            return float(value)
        return None

    def _materials_from_entity(self, material: Any) -> list[Any]:
        """IfcMaterial entities behind a material select (layer sets, lists, constituents, profiles)."""
        if material is None:
            return []
        if material.is_a("IfcMaterial"):
            return [material]
        children: list[Any] = []
        if material.is_a("IfcMaterialList"):
            children = list(getattr(material, "Materials", []) or [])
        elif material.is_a("IfcMaterialLayerSetUsage"):
            children = [getattr(material, "ForLayerSet", None)]
        elif material.is_a("IfcMaterialProfileSetUsage"):
            children = [getattr(material, "ForProfileSet", None)]
        elif material.is_a("IfcMaterialLayerSet"):
            children = [getattr(layer, "Material", None) for layer in list(getattr(material, "MaterialLayers", []) or [])]
        elif material.is_a("IfcMaterialConstituentSet"):
            children = [getattr(c, "Material", None) for c in list(getattr(material, "MaterialConstituents", []) or [])]
        elif material.is_a("IfcMaterialProfileSet"):
            children = [getattr(p, "Material", None) for p in list(getattr(material, "MaterialProfiles", []) or [])]
        result: list[Any] = []
        for child in children:
            result.extend(self._materials_from_entity(child))
        return result

    @staticmethod
    def _to_str(value: Any) -> str | None:
        """Convert IFC attribute values to normalized optional strings."""
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _unique(values: list[str | None]) -> list[str]:
        """Return non-empty unique strings preserving first-seen order."""
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            if value is None:
                continue
            normalized = value.strip()
            if not normalized:
                continue
            if normalized not in seen:
                seen.add(normalized)
                result.append(normalized)
        return result
