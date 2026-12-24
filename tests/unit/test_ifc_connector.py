"""Unit tests for IFC connector extraction (quantities only: carbon is computed by the carbon module)."""

from __future__ import annotations

from pathlib import Path

import ifcopenshell
import ifcopenshell.guid

from backend.core.types import SourceType
from backend.pipeline.connectors.ifc_connector import IFCConnector


def _build_synthetic_ifc(path: Path) -> dict[str, str]:
    """Create a minimal synthetic IFC file with quantities and materials."""
    model = ifcopenshell.file(schema="IFC4")

    storey = model.create_entity(
        "IfcBuildingStorey",
        GlobalId=ifcopenshell.guid.new(),
        Name="Level 1",
    )

    wall = model.create_entity(
        "IfcWall",
        GlobalId=ifcopenshell.guid.new(),
        Name="Wall A",
        Description="Concrete wall",
    )
    beam = model.create_entity(
        "IfcBeam",
        GlobalId=ifcopenshell.guid.new(),
        Name="Beam B",
        Description="Steel beam",
    )

    model.create_entity(
        "IfcRelContainedInSpatialStructure",
        GlobalId=ifcopenshell.guid.new(),
        RelatedElements=[wall, beam],
        RelatingStructure=storey,
    )

    concrete = model.create_entity("IfcMaterial", Name="Concrete")
    steel = model.create_entity("IfcMaterial", Name="Steel")
    model.create_entity(
        "IfcRelAssociatesMaterial",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[wall],
        RelatingMaterial=concrete,
    )
    model.create_entity(
        "IfcRelAssociatesMaterial",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[beam],
        RelatingMaterial=steel,
    )

    wall_qv = model.create_entity("IfcQuantityVolume", Name="NetVolume", VolumeValue=2.0)
    wall_qa = model.create_entity("IfcQuantityArea", Name="NetArea", AreaValue=10.0)
    wall_qset = model.create_entity(
        "IfcElementQuantity",
        Name="Qto_WallBaseQuantities",
        Quantities=[wall_qv, wall_qa],
    )
    model.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[wall],
        RelatingPropertyDefinition=wall_qset,
    )

    beam_qv = model.create_entity("IfcQuantityVolume", Name="NetVolume", VolumeValue=1.0)
    beam_qa = model.create_entity("IfcQuantityArea", Name="NetArea", AreaValue=5.0)
    beam_ql = model.create_entity("IfcQuantityLength", Name="Length", LengthValue=6.0)
    beam_qw = model.create_entity("IfcQuantityWeight", Name="NetWeight", WeightValue=321.0)
    beam_qset = model.create_entity(
        "IfcElementQuantity",
        Name="Qto_BeamBaseQuantities",
        Quantities=[beam_qv, beam_qa, beam_ql, beam_qw],
    )
    # Test data: an arbitrary density, not a real material property.
    density = model.create_entity(
        "IfcPropertySingleValue", Name="MassDensity", NominalValue=model.create_entity("IfcMassDensityMeasure", 1234.0)
    )
    model.create_entity("IfcMaterialProperties", Name="Pset_MaterialCommon", Properties=[density], Material=steel)
    model.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[beam],
        RelatingPropertyDefinition=beam_qset,
    )

    model.write(str(path))
    return {"wall_guid": wall.GlobalId, "beam_guid": beam.GlobalId}


def test_ifc_connector_extracts_elements_and_quantities(tmp_path: Path) -> None:
    """Connector extracts elements, materials and quantities, and computes no carbon."""
    ifc_path = tmp_path / "synthetic.ifc"
    ids = _build_synthetic_ifc(ifc_path)

    connector = IFCConnector(ifc_path)
    result = connector.run()

    assert result.status == "success"
    assert result.validation.is_valid
    assert len(result.chunks) == 2

    by_guid = {chunk.metadata["guid"]: chunk.metadata for chunk in result.chunks}
    wall_meta = by_guid[ids["wall_guid"]]
    beam_meta = by_guid[ids["beam_guid"]]

    assert wall_meta["ifc_type"] == "IfcWall"
    assert wall_meta["storey"] == "Level 1"
    assert wall_meta["materials"] == ["Concrete"]
    assert wall_meta["volume_m3"] == 2.0
    assert wall_meta["area_m2"] == 10.0
    assert wall_meta["mass_kg"] is None and wall_meta["density_kg_m3"] is None

    assert beam_meta["ifc_type"] == "IfcBeam"
    assert beam_meta["materials"] == ["Steel"]
    assert (beam_meta["length_m"], beam_meta["mass_kg"], beam_meta["density_kg_m3"]) == (6.0, 321.0, 1234.0)

    for chunk in result.chunks:
        assert "carbon_kgco2e" not in chunk.metadata
        assert "carbon" not in chunk.text.lower()

    assert all(chunk.source_type == SourceType.IFC for chunk in result.chunks)

def test_ifc_connector_handles_elements_without_material_or_volume(tmp_path: Path) -> None:
    """Connector should gracefully handle missing quantities/materials without crashing."""
    model = ifcopenshell.file(schema="IFC4")
    model.create_entity("IfcSlab", GlobalId=ifcopenshell.guid.new(), Name="Slab C")
    ifc_path = tmp_path / "minimal.ifc"
    model.write(str(ifc_path))

    result = IFCConnector(ifc_path).run()

    assert result.status == "success"
    assert result.chunks
    metadata = result.chunks[0].metadata
    assert metadata["volume_m3"] is None
    assert metadata["materials"] == []
    assert "carbon_kgco2e" not in metadata
