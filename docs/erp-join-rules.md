# ERP join rules

Match rules used by `erp-join` (`src/erpmap/pipeline/join.py`) to attach the
rates spine (gantry ids from the LTA 1PCU base-rate table) onto gantry line
geometry. Deterministic and applied in order; rates are the spine (a left
join), so every rates gantry id ends up either `matched` or explicitly
reported as `unplaced` / `ambiguous` / `crosswalked`. Geometry lines with no
spine match are `archive` (historical or decommissioned; never published as
presence). Unmatched rows are reported, never guessed.

1. **Spine -> mirror by number.** A rates gantry id matches a
   data.gov.sg mirror feature when `GNTRY_NUM` is equal. Duplicate numbers
   across mirror features mark the id `ambiguous` and send it to the
   crosswalk.
2. **Mirror -> shapefile by proximity.** The nearest ERP Gantry shapefile
   line is selected by endpoint-to-segment distance in WGS84 (SVY21 lines are
   transformed with the `.prj` inverse transverse mercator, implemented in
   the join module). Threshold: 40 m. Ties within 1 m mark the row
   `ambiguous`.
3. **Uncovered spine ids.** When the mirror has no feature with the gantry
   number, the id goes straight to the crosswalk seed list.
4. **Crosswalk re-validation.** Committed crosswalk rows are re-validated
   every run against the current geometry: the stored distance is recomputed
   and a drift over 40 m flags the row `stale` (treated as `unplaced` until
   re-reviewed). A row that survives re-validation attaches its shapefile
   record's geometry to the spine row, exactly as an auto match does.

Rule constants: match threshold 40 m, tie window 1 m. Committed crosswalk
file: `data/erp/crosswalk.csv` (human-curated `evidence` and `reviewed_on`
columns; the join preserves existing rows and seeds new ones blank).
