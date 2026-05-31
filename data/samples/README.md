# Sample Data

This folder contains reproducible public/synthetic sample data for local demos.

## Files

- `pdf/inspection_report_1.pdf`
  - Synthetic native-text inspection report for a residential `R+4` building in Luxembourg.
  - Includes observations by level (facade cracks at level 2, basement humidity traces, slab corrosion at level 3) and dated recommendations.

- `pdf/inspection_report_2.pdf`
  - Synthetic follow-up report two years later.
  - Exported as image-based PDF to simulate scanned/degraded document quality and exercise OCR fallback.

- `ifc/building_sample.ifc`
  - Minimal synthetic IFC4 model with representative wall/slab elements, materials, and quantities.
  - Used to validate IFC extraction and embodied carbon estimation flow.

## Reproduce

Run:

```bash
cd backend
uv run python ../scripts/seed.py
```

The script creates the project `Residence Les Acacias - Demo` and ingests all bundled samples through the orchestrator.

## Note on CSV

CSV sample ingestion was intentionally removed from the current architecture and this sample set.
The active MVP data sources are PDF, IFC, and Geoportail API enrichment.
