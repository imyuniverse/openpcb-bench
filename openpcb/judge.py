"""OpenPCB Bench v0.2 Electrical Judge (4-Layer Gate + Immutable Netlist Parity + Geometry-Invariant Physics Proxies).

Remediations in electrical-judge-v0.2.0 (addressing independent audit P0/P1 findings):
  - P0-2: L1 enforces immutable reference netlist/footprint/pad parity (`L1_REF_NETLIST_TAMPERED`);
          L3 fails CLOSED (`E*_NET_MISSING`) whenever any spec-declared net is absent or unrouted.
  - P0-3: Return-path plane-split check merges all collinear/connected net traces via `unary_union`
          before subtracting actual filled reference-plane polygons (100% invariant to segment subdivision).
  - P1-2: Crosstalk proxy (`E5_CROSSTALK_NEXT_PROXY`) models edge-rate-dependent coupled saturation length
          `L_sat = 0.5 * v_p * edge_rate_ns` and microstrip backward coupling `1 / (1 + (D/H)^2)`.
  - P1-3: Honest IPC-2221 naming (`E1_AMPACITY_IPC2221_PROXY`), KCL nodal-conductance IR drop solver,
          pad-to-pad decoupling distance, true closed Edge.Cuts loop verification, and separate reporting
          of `kicad_raw_drc_passed` vs `l1_integrity` vs `l2_fab_rules` vs `l3_electrical_proxy`.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import networkx as nx
import numpy as np
from shapely.affinity import rotate as shapely_rotate
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import linemerge, unary_union

from .bom_snapshot import estimate_board_cost_frozen, resolve_fab_tier
from .kicad_runner import inspect_board_pcbnew, run_kicad_drc
from .versions import (
    BENCH_VERSION,
    JUDGE_V04_VERSION,
    KICAD_VERSION_PIN,
    MAX_MAIN_LEADERBOARD_LAYERS,
    SCHEMA_VERSION_V04,
    VERIFICATION_STATUS,
)

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_VERSION = "ref-manifest-v0.2.2"
REQUIRED_MANIFEST_KEYS = (
    "manifest_version",
    "copper_layers",
    "footprint_pad_nets",
    "routable_nets",
    "board_outline",
    "keepout_zones",
    "mounting_holes",
    "courtyards",
)
COPPER_RHO_OHM_MM = 1.724e-5
OZ_TO_MM = 0.0348
FR4_PROP_VEL_MM_PER_NS = 150.0  # ~c / sqrt(er_eff) for FR4 microstrip


@dataclass
class AttributionFinding:
    layer: str  # L1 | L2_RAW_DRC | L2_FAB | L3 | L4
    rule_id: str
    status: str  # PASS | FAIL | WARN | INDETERMINATE
    net_name: str
    measured: float | str | None
    limit: float | str | None
    unit: str
    message: str
    location_mm: list[float] | None = None


def _rel_path(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(ROOT))
    except Exception:
        return p.name


def _outline_polygons_to_geom(outline_polys: list[dict[str, Any]]) -> Any | None:
    """Convert extracted outline polygon dicts ({exterior, holes}) to a valid Shapely geometry."""
    polys = []
    for item in outline_polys or []:
        ext = item.get("exterior", [])
        if len(ext) >= 3:
            holes = [h for h in item.get("holes", []) if len(h) >= 3]
            poly = Polygon(ext, holes)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty and poly.area > 0:
                polys.append(poly)
    return unary_union(polys) if polys else None


def _rings_to_geom(rings: list[list[list[float]]]) -> Any | None:
    """Convert a list of 2D coordinate rings into a valid Shapely geometry."""
    polys = []
    for ring in rings or []:
        if len(ring) >= 3:
            poly = Polygon(ring)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty and poly.area > 0:
                polys.append(poly)
    return unary_union(polys) if polys else None


def _extract_mounting_holes(geom: dict[str, Any]) -> list[dict[str, Any]]:
    """Identify immutable mounting holes (NPTH holes or H*/MH*/MountingHole drilled pads)."""
    fp_by_ref = {fp["ref"]: fp for fp in geom.get("footprints", [])}
    holes = []
    for p in geom.get("pads", []):
        drill = float(p.get("drill_mm", 0.0))
        if drill <= 0.0:
            continue
        ref = str(p.get("ref", ""))
        fp_lib = str((fp_by_ref.get(ref) or {}).get("footprint", "")).lower()
        is_npth = bool(p.get("is_npth", False))
        ref_upper = ref.upper()
        is_mh_fp = (
            ref_upper.startswith("MH")
            or (ref_upper.startswith("H") and (len(ref_upper) == 1 or ref_upper[1:].isdigit()))
            or "mountinghole" in fp_lib
            or "mounting_hole" in fp_lib
        )
        if is_npth or is_mh_fp:
            dx = round(float(p.get("drill_x_mm", drill)), 4)
            dy = round(float(p.get("drill_y_mm", drill)), 4)
            if dx <= 0.0:
                dx = round(drill, 4)
            if dy <= 0.0:
                dy = round(drill, 4)
            dshape = str(p.get("drill_shape") or ("oval" if abs(dx - dy) > 1e-4 else "circle"))
            holes.append({
                "ref": ref,
                "pad": str(p.get("pad", "")),
                "x_mm": round(float(p["x_mm"]), 4),
                "y_mm": round(float(p["y_mm"]), 4),
                "drill_mm": round(min(dx, dy), 4),
                "drill_x_mm": dx,
                "drill_y_mm": dy,
                "drill_shape": dshape,
                "orientation_deg": round(float(p.get("orientation_deg", 0.0)), 3),
                "is_npth": is_npth,
            })
    return sorted(holes, key=lambda h: (h["ref"], h["pad"], h["x_mm"], h["y_mm"]))


def _extract_keepout_zones(geom: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized keepout/rule-area zones for immutable parity checks."""
    out = []
    for z in geom.get("zones", []):
        if not z.get("is_keepout"):
            continue
        pts = [[round(float(pt[0]), 4), round(float(pt[1]), 4)] for pt in z.get("outline_mm", [])]
        out.append({
            "layers": sorted(z.get("layers", [])),
            "outline_mm": pts,
            "keepout_copper": bool(z.get("keepout_copper", False)),
            "keepout_tracks": bool(z.get("keepout_tracks", False)),
            "keepout_vias": bool(z.get("keepout_vias", False)),
            "keepout_pads": bool(z.get("keepout_pads", False)),
            "keepout_footprints": bool(z.get("keepout_footprints", False)),
        })
    return sorted(out, key=lambda k: (k["layers"], k["outline_mm"]))


def extract_reference_manifest(
    geom_or_path: dict[str, Any] | Path,
    *,
    extended: bool = False,
    in_sandbox: bool = False,
) -> dict[str, Any]:
    """Extract immutable reference manifest.

    Default output is byte-compatible with the frozen ref-manifest-v0.2.2 hashes used by the
    S1 routing catalog. Pass ``extended=True`` (or call ``extract_reference_manifest_v04``) to add
    footprint geometry/pose, stackup signature, copper-pour definitions and rule-file hashes for
    the v0.4 Integrity pre-gate.
    """
    geom = inspect_board_pcbnew(geom_or_path, in_sandbox=in_sandbox) if isinstance(geom_or_path, Path) else geom_or_path
    if not geom.get("load_ok"):
        raise ValueError(f"Cannot extract reference manifest: {geom.get('error')}")
    fp_pads: dict[str, dict[str, str]] = {}
    courtyards: dict[str, dict[str, Any]] = {}
    for fp in geom["footprints"]:
        fp_pads.setdefault(fp["ref"], {})
        courtyards[fp["ref"]] = {
            "layer": fp["layer"],
            "x_mm": round(float(fp["x_mm"]), 4),
            "y_mm": round(float(fp["y_mm"]), 4),
            "orientation_deg": round(float(fp.get("orientation_deg", 0.0)), 3),
            "courtyards": fp.get("courtyards", {}),
        }
    for p in geom["pads"]:
        fp_pads.setdefault(p["ref"], {})[str(p["pad"])] = str(p["net_name"])
    routable_nets = sorted({n["name"] for n in geom["nets"] if n["code"] > 0 and n["pad_count"] >= 2})

    # v0.4 Integrity extension: immutable footprint geometry + fixed pose, stackup, copper-pour
    # definitions and (when extracted from a Path) project/DRC rule file hashes. These extra keys
    # are additive so historical v0.2.2 manifests keep validating unchanged.
    fp_geometry: dict[str, dict[str, Any]] = {}
    pads_by_ref: dict[str, list[dict[str, Any]]] = {}
    for p in geom["pads"]:
        pads_by_ref.setdefault(p["ref"], []).append(p)
    for fp in geom["footprints"]:
        ref = fp["ref"]
        fpad_list = []
        for p in sorted(pads_by_ref.get(ref, []), key=lambda x: (str(x["pad"]), float(x["x_mm"]), float(x["y_mm"]))):
            fpad_list.append({
                "pad": str(p["pad"]), "x_mm": round(float(p["x_mm"]), 4), "y_mm": round(float(p["y_mm"]), 4),
                "w_mm": round(float(p["w_mm"]), 4), "h_mm": round(float(p["h_mm"]), 4),
                "orientation_deg": round(float(p.get("orientation_deg", 0.0)), 3),
                "shape": p.get("shape"), "drill_mm": round(float(p.get("drill_mm", 0.0)), 4),
                "drill_x_mm": round(float(p.get("drill_x_mm", p.get("drill_mm", 0.0))), 4),
                "drill_y_mm": round(float(p.get("drill_y_mm", p.get("drill_mm", 0.0))), 4),
                "is_th": bool(p.get("is_th")), "is_npth": bool(p.get("is_npth")),
                "layer_set": sorted(str(x) for x in p.get("layer_set", [])),
            })
        fp_geometry[ref] = {
            "footprint": fp.get("footprint"), "value": fp.get("value"),
            "layer": fp.get("layer"), "x_mm": round(float(fp["x_mm"]), 4), "y_mm": round(float(fp["y_mm"]), 4),
            "orientation_deg": round(float(fp.get("orientation_deg", 0.0)), 3), "pads": fpad_list,
        }
    copper_zone_defs = []
    for z in geom.get("zones", []):
        pts = [[round(float(pt[0]), 4), round(float(pt[1]), 4)] for pt in z.get("outline_mm", [])]
        copper_zone_defs.append({
            "net_name": z.get("net_name") or "", "is_keepout": bool(z.get("is_keepout")),
            "layers": sorted(str(x) for x in z.get("layers", [])), "outline_mm": pts,
            "keepout_copper": bool(z.get("keepout_copper")), "keepout_tracks": bool(z.get("keepout_tracks")),
            "keepout_vias": bool(z.get("keepout_vias")), "keepout_pads": bool(z.get("keepout_pads")),
            "keepout_footprints": bool(z.get("keepout_footprints")),
        })
    copper_zone_defs.sort(key=lambda x: (x["layers"], x["is_keepout"], x["net_name"], x["outline_mm"]))
    stackup_sig = {
        "copper_layers": geom["copper_layers"],
        "board_thickness_mm": round(float(geom.get("board_thickness_mm", 0.0)), 4),
    }
    rule_files = {}
    if isinstance(geom_or_path, Path):
        # Key by logical file kind rather than basename so a pure project rename with identical
        # frozen DRC constraints is not misclassified as tampering.
        for suffix in (".kicad_dru", ".kicad_pro"):
            sib = geom_or_path.with_suffix(suffix)
            if sib.is_file():
                rule_files[suffix] = hashlib.sha256(sib.read_bytes()).hexdigest()
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "copper_layers": geom["copper_layers"],
        "footprint_pad_nets": fp_pads,
        "routable_nets": routable_nets,
        "board_outline": {
            "polygons": geom.get("board_outline_polygons", []),
            "bbox_mm": geom.get("outline_bbox_mm"),
            "area_cm2": geom.get("area_cm2", 0.0),
        },
        "keepout_zones": _extract_keepout_zones(geom),
        "mounting_holes": _extract_mounting_holes(geom),
        "courtyards": courtyards,
        "footprint_geometry": fp_geometry,
        "stackup": stackup_sig,
        "copper_zones": copper_zone_defs,
    }
    if rule_files:
        manifest["rule_files_sha256"] = rule_files
    if not extended:
        for _k in ("footprint_geometry", "stackup", "copper_zones", "rule_files_sha256"):
            manifest.pop(_k, None)
    return manifest


def extract_reference_manifest_v04(geom_or_path: dict[str, Any] | Path, *, in_sandbox: bool = False) -> dict[str, Any]:
    """v0.4 extended manifest (old fields + geometry/stackup/zones/rules)."""
    return extract_reference_manifest(geom_or_path, extended=True, in_sandbox=in_sandbox)


def manifest_canonical_sha256(manifest: dict[str, Any]) -> str:
    """Canonical hash used by task manifests (must not depend on dict insertion order)."""
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def _is_valid_xy_ring(ring: Any) -> bool:
    if not isinstance(ring, list) or len(ring) < 3:
        return False
    for pt in ring:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            return False
        if not (_is_finite_number(pt[0]) and _is_finite_number(pt[1])):
            return False
    return True


def _validate_fab_limit(name: str, val: Any, tier_limit: float, tier_name: str, max_mm: float = 100.0) -> float:
    """Validate finiteness, numeric range, and non-loosening invariant for fab_min_* parameters."""
    if not _is_finite_number(tier_limit) or float(tier_limit) <= 0.0:
        raise ValueError(f"Invalid base fab tier limit for {name}: {tier_limit!r}")
    base = float(tier_limit)
    if val is None:
        return base
    if isinstance(val, bool):
        raise ValueError(f"{name} must be a finite positive number, got bool {val!r}")
    try:
        f = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite positive number, got {val!r}") from exc
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite (NaN/Inf rejected), got {val!r}")
    if f <= 0.0 or f > max_mm:
        raise ValueError(f"{name}={f} mm out of valid range (0, {max_mm}] mm")
    if f < base - 1e-6:
        raise ValueError(
            f"Refusing to loosen {name}={f} mm below '{tier_name}' fab tier "
            f"limit ({base} mm); select an explicit fab_tier (e.g. 'fine') so cost and DRC stay bound."
        )
    return f


def _validate_reference_manifest(ref_manifest: Any) -> list[AttributionFinding]:
    """Fail closed on missing, version-mismatched, zero-area, or structurally malformed reference manifests."""
    def _fail(rule_id: str, target: str, measured: str, msg: str) -> list[AttributionFinding]:
        return [AttributionFinding("L1", rule_id, "FAIL", target, measured, MANIFEST_VERSION, "manifest", msg)]

    if not isinstance(ref_manifest, dict):
        return _fail("L1_REF_MANIFEST_INVALID", "*", type(ref_manifest).__name__, "Reference manifest must be a JSON object.")

    missing = [k for k in REQUIRED_MANIFEST_KEYS if k not in ref_manifest]
    if missing:
        return _fail(
            "L1_REF_MANIFEST_INCOMPLETE", "*", ",".join(missing),
            f"Reference manifest is missing required anti-cheat fields ({', '.join(missing)}); "
            f"regenerate with extract_reference_manifest() ({MANIFEST_VERSION}).",
        )

    mv = ref_manifest.get("manifest_version")
    if not isinstance(mv, str) or mv != MANIFEST_VERSION:
        return _fail(
            "L1_REF_MANIFEST_INVALID", "*", str(mv),
            f"Reference manifest version '{mv}' does not exactly match required '{MANIFEST_VERSION}'.",
        )

    cl = ref_manifest.get("copper_layers")
    if isinstance(cl, bool) or not isinstance(cl, int) or cl <= 0:
        return _fail("L1_REF_MANIFEST_INVALID", "*", str(cl), f"Reference manifest copper_layers must be a positive int, got {cl!r}.")

    fp_pads = ref_manifest.get("footprint_pad_nets")
    if not isinstance(fp_pads, dict) or any(
        not isinstance(ref, str) or not isinstance(pmap, dict)
        or any(not isinstance(pn, str) or not isinstance(nn, str) for pn, nn in pmap.items())
        for ref, pmap in fp_pads.items()
    ):
        return _fail("L1_REF_MANIFEST_INVALID", "*", "malformed_footprint_pad_nets", "Reference manifest footprint_pad_nets must map ref -> {pad: net_name}.")

    rnets = ref_manifest.get("routable_nets")
    if not isinstance(rnets, list) or any(not isinstance(n, str) for n in rnets):
        return _fail("L1_REF_MANIFEST_INVALID", "*", "malformed_routable_nets", "Reference manifest routable_nets must be a list of strings.")

    # Strict board_outline validation: non-empty list, finite coordinates, strictly positive polygon area.
    bo = ref_manifest.get("board_outline")
    if not isinstance(bo, dict):
        return _fail("L1_REF_MANIFEST_INVALID", "Edge.Cuts", "non_dict_board_outline", "Reference manifest board_outline must be an object.")
    polys = bo.get("polygons")
    if not isinstance(polys, list) or len(polys) == 0:
        return _fail(
            "L1_REF_MANIFEST_INCOMPLETE", "Edge.Cuts", "empty_board_outline_polygons",
            f"Reference manifest has empty board_outline.polygons; cannot verify Edge.Cuts outline parity ({MANIFEST_VERSION}).",
        )
    for idx, p_item in enumerate(polys):
        if not isinstance(p_item, dict) or not _is_valid_xy_ring(p_item.get("exterior")):
            return _fail("L1_REF_MANIFEST_INVALID", "Edge.Cuts", f"malformed_outline_polygon_{idx}", f"board_outline.polygons[{idx}].exterior is missing or malformed.")
        holes = p_item.get("holes", [])
        if not isinstance(holes, list) or any(not _is_valid_xy_ring(h) for h in holes):
            return _fail("L1_REF_MANIFEST_INVALID", "Edge.Cuts", f"malformed_outline_holes_{idx}", f"board_outline.polygons[{idx}].holes is malformed.")
    try:
        outline_geom = _outline_polygons_to_geom(polys)
    except Exception as exc:
        return _fail("L1_REF_MANIFEST_INVALID", "Edge.Cuts", "geometry_error", f"Failed to reconstruct board_outline polygon: {exc}")
    if outline_geom is None or outline_geom.is_empty or not math.isfinite(outline_geom.area) or outline_geom.area <= 1e-6:
        return _fail(
            "L1_REF_MANIFEST_INVALID", "Edge.Cuts", f"area={0.0 if outline_geom is None else round(float(outline_geom.area), 6)}",
            "Reference manifest board_outline polygon has zero or non-positive area (fail-closed).",
        )

    # Strict keepout_zones validation
    kos = ref_manifest.get("keepout_zones")
    if not isinstance(kos, list):
        return _fail("L1_REF_MANIFEST_INVALID", "keepout", "non_list_keepout_zones", "Reference manifest keepout_zones must be a list.")
    for idx, kz in enumerate(kos):
        if not isinstance(kz, dict) or not isinstance(kz.get("layers"), list) or any(not isinstance(ly, str) for ly in kz["layers"]):
            return _fail("L1_REF_MANIFEST_INVALID", f"keepout_{idx}", "malformed_keepout", f"keepout_zones[{idx}] has invalid structure/layers.")
        if not _is_valid_xy_ring(kz.get("outline_mm")):
            return _fail("L1_REF_MANIFEST_INVALID", f"keepout_{idx}", "malformed_keepout_ring", f"keepout_zones[{idx}].outline_mm is malformed.")
        try:
            kg = _rings_to_geom([kz["outline_mm"]])
        except Exception as exc:
            return _fail("L1_REF_MANIFEST_INVALID", f"keepout_{idx}", "geometry_error", f"keepout_zones[{idx}] geometry invalid: {exc}")
        if kg is None or kg.is_empty or kg.area <= 1e-6:
            return _fail("L1_REF_MANIFEST_INVALID", f"keepout_{idx}", "zero_area_keepout", f"keepout_zones[{idx}] has non-positive area.")

    # Strict mounting_holes validation
    mhs = ref_manifest.get("mounting_holes")
    if not isinstance(mhs, list):
        return _fail("L1_REF_MANIFEST_INVALID", "mounting_holes", "non_list_mounting_holes", "Reference manifest mounting_holes must be a list.")
    for idx, mh in enumerate(mhs):
        if not isinstance(mh, dict):
            return _fail("L1_REF_MANIFEST_INVALID", f"mh_{idx}", "malformed_mh", f"mounting_holes[{idx}] must be an object.")
        if not (_is_finite_number(mh.get("x_mm")) and _is_finite_number(mh.get("y_mm")) and _is_finite_number(mh.get("drill_mm")) and float(mh["drill_mm"]) > 0.0):
            return _fail("L1_REF_MANIFEST_INVALID", f"mh_{idx}", "invalid_mh_coords", f"mounting_holes[{idx}] has invalid coordinates or drill_mm.")
        for dk in ("drill_x_mm", "drill_y_mm"):
            if dk in mh and (not _is_finite_number(mh[dk]) or float(mh[dk]) <= 0.0):
                return _fail("L1_REF_MANIFEST_INVALID", f"mh_{idx}", f"invalid_{dk}", f"mounting_holes[{idx}].{dk} must be finite positive.")
        if "orientation_deg" in mh and not _is_finite_number(mh["orientation_deg"]):
            return _fail("L1_REF_MANIFEST_INVALID", f"mh_{idx}", "invalid_orientation", f"mounting_holes[{idx}].orientation_deg must be finite.")
        if "is_npth" not in mh or not isinstance(mh["is_npth"], bool):
            return _fail("L1_REF_MANIFEST_INVALID", f"mh_{idx}", "invalid_is_npth", f"mounting_holes[{idx}].is_npth must be a bool.")

    # Strict courtyards validation
    cys = ref_manifest.get("courtyards")
    if not isinstance(cys, dict):
        return _fail("L1_REF_MANIFEST_INVALID", "courtyards", "non_dict_courtyards", "Reference manifest courtyards must be an object.")
    for ref, entry in cys.items():
        if not isinstance(ref, str) or not isinstance(entry, dict) or not isinstance(entry.get("layer"), str) or not isinstance(entry.get("courtyards"), dict):
            return _fail("L1_REF_MANIFEST_INVALID", str(ref), "malformed_courtyard_entry", f"courtyards['{ref}'] has invalid structure.")
        for cy_layer, rings in entry["courtyards"].items():
            if not isinstance(cy_layer, str) or not isinstance(rings, list):
                return _fail("L1_REF_MANIFEST_INVALID", ref, "malformed_courtyard_rings", f"courtyards['{ref}']['{cy_layer}'] must be a list of rings.")
            if rings:
                if any(not _is_valid_xy_ring(r) for r in rings):
                    return _fail("L1_REF_MANIFEST_INVALID", ref, "malformed_courtyard_ring", f"courtyards['{ref}']['{cy_layer}'] contains malformed ring.")
                try:
                    cg = _rings_to_geom(rings)
                except Exception as exc:
                    return _fail("L1_REF_MANIFEST_INVALID", ref, "geometry_error", f"courtyards['{ref}']['{cy_layer}'] geometry error: {exc}")
                if cg is None or cg.is_empty or cg.area <= 1e-6:
                    return _fail("L1_REF_MANIFEST_INVALID", ref, "zero_area_courtyard", f"courtyards['{ref}']['{cy_layer}'] has non-positive area.")

    return []


def ipc2221_max_current_a(width_mm: float, copper_oz: float = 1.0, delta_t_c: float = 10.0, internal: bool = False) -> float:
    """IPC-2221 trace ampacity proxy (Amps): I = k * dT^0.44 * A^0.725 (k=0.048 external, 0.024 internal)."""
    if width_mm <= 0 or copper_oz <= 0 or delta_t_c <= 0:
        return 0.0
    width_mil = width_mm / 0.0254
    thick_mil = (copper_oz * OZ_TO_MM) / 0.0254
    area_sq_mil = width_mil * thick_mil
    k = 0.024 if internal else 0.048
    return k * (delta_t_c ** 0.44) * (area_sq_mil ** 0.725)


# Backwards-compatible alias
ipc2152_max_current_a = ipc2221_max_current_a


def microstrip_z0_ohm(width_mm: float, h_mm: float, er: float = 4.4, t_mm: float = 0.0348) -> float:
    """IPC-2141 / Hammerstad-Jensen microstrip characteristic impedance approximation (Ohms)."""
    if width_mm <= 0 or h_mm <= 0 or er <= 1.0:
        return 0.0
    w_eff = width_mm + (t_mm / math.pi) * math.log(
        4.0 * math.e / math.sqrt((t_mm / h_mm) ** 2 + (t_mm / (width_mm * math.pi + 1.1 * t_mm * math.pi)) ** 2)
    )
    u = w_eff / h_mm
    er_eff = (er + 1.0) / 2.0 + ((er - 1.0) / 2.0) / math.sqrt(1.0 + 12.0 / max(u, 1e-6))
    if u <= 1.0:
        z0 = (60.0 / math.sqrt(er_eff)) * math.log(8.0 / u + 0.25 * u)
    else:
        z0 = (120.0 * math.pi / math.sqrt(er_eff)) / (u + 1.393 + 0.667 * math.log(u + 1.444))
    return round(z0, 2)


def stripline_z0_ohm(width_mm: float, b_mm: float, er: float = 4.4, t_mm: float = 0.0348) -> float:
    """IPC-2141 centered stripline characteristic impedance approximation (Ohms)."""
    if width_mm <= 0 or b_mm <= 0 or er <= 1.0:
        return 0.0
    denom = max(0.8 * width_mm + t_mm, 1e-6)
    arg = 1.9 * b_mm / denom
    if arg <= 1.0:
        return 10.0
    return round((60.0 / math.sqrt(er)) * math.log(arg), 2)


def ipc2221_min_clearance_mm(peak_voltage_v: float, coated: bool = True) -> float:
    """IPC-2221B Table 6-1 minimum conductor spacing (external coated B4 vs uncoated B2)."""
    v = abs(peak_voltage_v)
    if v <= 30:
        return 0.05 if coated else 0.10
    if v <= 100:
        return 0.13 if coated else 0.60
    if v <= 150:
        return 0.40 if coated else 0.60
    if v <= 300:
        return 0.40 if coated else 1.25
    if v <= 500:
        return 0.80 if coated else 2.50
    return 0.80 + 0.00305 * (v - 500.0)


def _stadium_or_circle(x: float, y: float, w_mm: float, h_mm: float, orientation_deg: float = 0.0) -> Any:
    """Build exact rotated circle/stadium polygon in KiCad Y-down coordinates."""
    r_x = max(w_mm / 2.0, 0.005)
    r_y = max(h_mm / 2.0, 0.005)
    if abs(r_x - r_y) <= 1e-4:
        return Point(x, y).buffer(r_x)
    if r_x > r_y:
        span = r_x - r_y
        geom = LineString([(x - span, y), (x + span, y)]).buffer(r_y)
    else:
        span = r_y - r_x
        geom = LineString([(x, y - span), (x, y + span)]).buffer(r_x)
    if abs(orientation_deg % 360.0) > 1e-3:
        # KiCad uses Y-down coordinates where positive OrientationDegrees rotates visually CCW (= -angle in Shapely Y-up).
        geom = shapely_rotate(geom, -float(orientation_deg), origin=(x, y))
    return geom


def _pad_polygon(p: dict[str, Any], margin: float = 0.0) -> Any:
    """Accurate rotated geometric pad representation (rectangle/circle/oval in KiCad Y-down coordinates)."""
    x, y = float(p["x_mm"]), float(p["y_mm"])
    w = max(float(p["w_mm"]), 0.10) + 2.0 * margin
    h = max(float(p["h_mm"]), 0.10) + 2.0 * margin
    orient = float(p.get("orientation_deg", 0.0))
    shape = p.get("shape")
    if shape == "circle":
        return Point(x, y).buffer(max(w, h) / 2.0)
    if shape == "oval":
        return _stadium_or_circle(x, y, w, h, orientation_deg=orient)
    geom = box(x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0)
    if abs(orient % 360.0) > 1e-3:
        geom = shapely_rotate(geom, -orient, origin=(x, y))
    return geom


def _drill_hole_polygon(hole: dict[str, Any]) -> Any:
    """Exact rotated drill hole polygon (supports both round holes and oblong/oval slots)."""
    x, y = float(hole["x_mm"]), float(hole["y_mm"])
    dx = float(hole.get("drill_x_mm", hole.get("drill_mm", 0.0)))
    dy = float(hole.get("drill_y_mm", hole.get("drill_mm", 0.0)))
    if dx <= 0.0:
        dx = float(hole.get("drill_mm", 0.0))
    if dy <= 0.0:
        dy = float(hole.get("drill_mm", 0.0))
    orient = float(hole.get("orientation_deg", 0.0))
    if hole.get("drill_shape") == "oval" or abs(dx - dy) > 1e-4:
        return _stadium_or_circle(x, y, dx, dy, orientation_deg=orient)
    return Point(x, y).buffer(max(dx, dy) / 2.0)


def _zone_geometry(z: dict[str, Any], *, filled_layer: str | None = None) -> Any | None:
    """Prefer actual KiCad filled copper polygons (with holes!) over raw zone outline."""
    polys = []
    if z.get("filled_polygons_mm"):
        for fp in z["filled_polygons_mm"]:
            if filled_layer is not None and fp.get("layer") != filled_layer:
                continue
            ext = fp.get("exterior", [])
            if len(ext) >= 3:
                holes = [h for h in fp.get("holes", []) if len(h) >= 3]
                poly = Polygon(ext, holes)
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if not poly.is_empty and poly.area > 0:
                    polys.append(poly)
    if filled_layer is None and not polys and len(z.get("outline_mm", [])) >= 3:
        poly = Polygon(z["outline_mm"])
        if not poly.is_valid:
            poly = poly.buffer(0)
        if not poly.is_empty and poly.area > 0:
            polys.append(poly)
    return unary_union(polys) if polys else None


def _check_closed_outline(geom: dict[str, Any]) -> bool:
    """Verify Edge.Cuts forms a genuinely closed board outline with positive area."""
    if geom.get("area_cm2", 0.0) <= 0.0:
        return False
    prims = geom.get("edge_cuts_primitives", [])
    if not prims:
        return False
    # If any single closed primitive (rect, circle, polygon) exists, outline is closed
    if any(p.get("is_closed") for p in prims):
        return True
    # Otherwise verify open line/arc segments form a closed cycle (every endpoint vertex has degree >= 2)
    G = nx.Graph()
    def snap(x: float, y: float) -> tuple[int, int]:
        return (round(x * 20), round(y * 20))  # 0.05 mm snap tolerance
    seg_count = 0
    for p in prims:
        if "x1" in p and "x2" in p:
            u = snap(p["x1"], p["y1"])
            v = snap(p["x2"], p["y2"])
            if u != v:
                G.add_edge(u, v)
                seg_count += 1
    if seg_count < 3 or G.number_of_nodes() < 3:
        return False
    # Check at least one closed cycle exists and all endpoints in largest component are closed
    largest = max(nx.connected_components(G), key=len)
    sub = G.subgraph(largest)
    return len(largest) >= 3 and all(deg >= 2 for _, deg in sub.degree())


def _check_reference_netlist_parity(geom: dict[str, Any], ref_manifest: dict[str, Any]) -> list[AttributionFinding]:
    """P0-2 FIX: Enforce immutable footprint, pad, and net-membership parity against task ground truth."""
    findings: list[AttributionFinding] = []
    actual_fp_pads: dict[str, dict[str, str]] = {}
    for fp in geom["footprints"]:
        actual_fp_pads.setdefault(fp["ref"], {})
    for p in geom["pads"]:
        actual_fp_pads.setdefault(p["ref"], {})[str(p["pad"])] = str(p["net_name"])

    ref_fp_pads = ref_manifest.get("footprint_pad_nets", {})
    for ref, expected_pads in ref_fp_pads.items():
        if ref not in actual_fp_pads:
            findings.append(AttributionFinding(
                "L1", "L1_REF_NETLIST_TAMPERED", "FAIL", ref, "missing_footprint", ref, "ref",
                f"Required footprint '{ref}' from immutable task manifest was deleted from submission.",
            ))
            continue
        for pad_num, exp_net in expected_pads.items():
            if pad_num not in actual_fp_pads[ref]:
                findings.append(AttributionFinding(
                    "L1", "L1_REF_NETLIST_TAMPERED", "FAIL", exp_net or ref, f"missing_pad_{ref}.{pad_num}", exp_net, "pad",
                    f"Required pad '{ref}.{pad_num}' (net '{exp_net}') was deleted from submission.",
                ))
            elif actual_fp_pads[ref][pad_num] != exp_net:
                findings.append(AttributionFinding(
                    "L1", "L1_REF_NETLIST_TAMPERED", "FAIL", exp_net or ref,
                    actual_fp_pads[ref][pad_num], exp_net, "net_name",
                    f"Pad '{ref}.{pad_num}' net altered from '{exp_net}' to '{actual_fp_pads[ref][pad_num]}'.",
                ))

    actual_nets = {p["net_name"] for p in geom["pads"] if p["net_name"]}
    for rn in ref_manifest.get("routable_nets", []):
        if rn not in actual_nets:
            findings.append(AttributionFinding(
                "L1", "L1_REF_NETLIST_TAMPERED", "FAIL", rn, "missing_net", rn, "net",
                f"Required routable net '{rn}' from immutable task manifest is missing from submission.",
            ))
    return findings


def _check_reference_outline_parity(geom: dict[str, Any], ref_manifest: dict[str, Any]) -> list[AttributionFinding]:
    """Enforce geometric parity of Edge.Cuts outline (prevents expanding/altering board outline to dodge congestion)."""
    ref_outline = ref_manifest.get("board_outline")
    if not ref_outline:
        return []
    ref_poly = _outline_polygons_to_geom(ref_outline.get("polygons", []))
    if ref_poly is None:
        return []
    actual_poly = _outline_polygons_to_geom(geom.get("board_outline_polygons", []))
    if actual_poly is None or actual_poly.is_empty:
        return [AttributionFinding(
            "L1", "L1_OUTLINE_TAMPERED", "FAIL", "Edge.Cuts", "missing_or_invalid_outline", "match_reference_outline", "mm2",
            "Submitted Edge.Cuts outline is missing or invalid compared to immutable reference board outline.",
        )]
    sym_diff_mm2 = round(float(ref_poly.symmetric_difference(actual_poly).area), 4)
    hausdorff_mm = round(float(ref_poly.hausdorff_distance(actual_poly)), 4)
    if sym_diff_mm2 > 0.5 or hausdorff_mm > 0.15:
        return [AttributionFinding(
            "L1", "L1_OUTLINE_TAMPERED", "FAIL", "Edge.Cuts", sym_diff_mm2, 0.5, "mm2",
            f"Edge.Cuts outline deviated from immutable reference (sym_diff={sym_diff_mm2:.3f} mm^2, "
            f"hausdorff={hausdorff_mm:.3f} mm; ref area={ref_poly.area:.2f} mm^2 vs actual={actual_poly.area:.2f} mm^2).",
        )]
    return []


def _check_reference_keepout_parity(geom: dict[str, Any], ref_manifest: dict[str, Any]) -> list[AttributionFinding]:
    """Enforce immutable keepout coverage via geometric union per (layer, restriction_flag) (invariant to polygon splitting)."""
    ref_keepouts = ref_manifest.get("keepout_zones")
    if not ref_keepouts:
        return []
    actual_keepouts = _extract_keepout_zones(geom)
    flag_keys = ("keepout_copper", "keepout_tracks", "keepout_vias", "keepout_pads", "keepout_footprints")

    def _union_by_layer_flag(klist: list[dict[str, Any]]) -> dict[tuple[str, str], Any]:
        buckets: dict[tuple[str, str], list[Any]] = {}
        for kz in klist:
            kg = _rings_to_geom([kz["outline_mm"]]) if kz.get("outline_mm") else None
            if kg is None:
                continue
            for ly in kz.get("layers", []):
                for fk in flag_keys:
                    if kz.get(fk):
                        buckets.setdefault((ly, fk), []).append(kg)
        return {k: unary_union(gs) for k, gs in buckets.items() if gs}

    ref_unions = _union_by_layer_flag(ref_keepouts)
    act_unions = _union_by_layer_flag(actual_keepouts)

    findings: list[AttributionFinding] = []
    for (ly, fk), ref_u in sorted(ref_unions.items()):
        act_u = act_unions.get((ly, fk))
        if act_u is None or act_u.is_empty:
            c = ref_u.centroid
            findings.append(AttributionFinding(
                "L1", "L1_KEEPOUT_TAMPERED", "FAIL", f"{ly}:{fk}", round(float(ref_u.area), 4), 0.25, "mm2",
                f"Reference keepout restriction '{fk}' on layer '{ly}' was deleted or relaxed.",
                location_mm=[round(c.x, 3), round(c.y, 3)],
            ))
            continue
        missing_area = round(float(ref_u.difference(act_u).area), 4)
        sym_diff = round(float(ref_u.symmetric_difference(act_u).area), 4)
        hausdorff = round(float(ref_u.hausdorff_distance(act_u)), 4)
        if missing_area > 0.25 or (sym_diff > 0.25 and hausdorff > 0.15):
            c = ref_u.centroid
            findings.append(AttributionFinding(
                "L1", "L1_KEEPOUT_TAMPERED", "FAIL", f"{ly}:{fk}", sym_diff, 0.25, "mm2",
                f"Reference keepout union for '{fk}' on layer '{ly}' deviated "
                f"(missing_area={missing_area:.3f} mm^2, sym_diff={sym_diff:.3f} mm^2, hausdorff={hausdorff:.3f} mm).",
                location_mm=[round(c.x, 3), round(c.y, 3)],
            ))
    return findings


def _check_reference_mounting_hole_parity(geom: dict[str, Any], ref_manifest: dict[str, Any]) -> list[AttributionFinding]:
    """Enforce immutable mounting-hole positions, NPTH attributes, and full 2D drill/slot geometry."""
    ref_holes = ref_manifest.get("mounting_holes")
    if not ref_holes:
        return []
    actual_holes = _extract_mounting_holes(geom)
    actual_geoms = [(ah, _drill_hole_polygon(ah)) for ah in actual_holes]
    findings: list[AttributionFinding] = []
    for rh in ref_holes:
        rg = _drill_hole_polygon(rh)
        matched = False
        for ah, ag in actual_geoms:
            if ah["is_npth"] != rh["is_npth"]:
                continue
            dist = math.hypot(ah["x_mm"] - rh["x_mm"], ah["y_mm"] - rh["y_mm"])
            if dist > 0.05:
                continue
            sym_diff = float(rg.symmetric_difference(ag).area)
            hausdorff = float(rg.hausdorff_distance(ag))
            if sym_diff <= 0.10 and hausdorff <= 0.08:
                matched = True
                break
        if not matched:
            dx = rh.get("drill_x_mm", rh["drill_mm"])
            dy = rh.get("drill_y_mm", rh["drill_mm"])
            findings.append(AttributionFinding(
                "L1", "L1_MOUNTING_HOLE_TAMPERED", "FAIL", rh["ref"] or "NPTH",
                "missing_or_altered", f"({rh['x_mm']},{rh['y_mm']}) {dx}x{dy}mm", "mm",
                f"Reference mounting hole '{rh['ref']}.{rh['pad']}' at ({rh['x_mm']}, {rh['y_mm']}) mm "
                f"(drill={dx}x{dy} mm, shape={rh.get('drill_shape', 'circle')}) was deleted, moved, rotated, or resized.",
                location_mm=[rh["x_mm"], rh["y_mm"]],
            ))
    return findings


def _check_reference_courtyard_parity(geom: dict[str, Any], ref_manifest: dict[str, Any]) -> list[AttributionFinding]:
    """Lock footprint courtyards (F.CrtYd/B.CrtYd) against deletion, shrinkage, or displacement."""
    ref_cys = ref_manifest.get("courtyards")
    if not ref_cys:
        return []
    actual_fps = {fp["ref"]: fp for fp in geom.get("footprints", [])}
    findings: list[AttributionFinding] = []
    for ref, expected in ref_cys.items():
        if ref not in actual_fps:
            findings.append(AttributionFinding(
                "L1", "L1_COURTYARD_TAMPERED", "FAIL", ref, "missing_footprint", ref, "ref",
                f"Footprint '{ref}' (with locked courtyard) is missing from submission.",
            ))
            continue
        afp = actual_fps[ref]
        if afp.get("layer") != expected.get("layer"):
            findings.append(AttributionFinding(
                "L1", "L1_COURTYARD_TAMPERED", "FAIL", ref, afp.get("layer"), expected.get("layer"), "layer",
                f"Footprint '{ref}' layer altered from '{expected.get('layer')}' to '{afp.get('layer')}'.",
                location_mm=[afp["x_mm"], afp["y_mm"]],
            ))
            continue
        # v0.4: fixed footprint pose (x/y/orientation/layer) is part of design preservation.
        pose_dx = abs(float(afp.get("x_mm", 0.0)) - float(expected.get("x_mm", 0.0)))
        pose_dy = abs(float(afp.get("y_mm", 0.0)) - float(expected.get("y_mm", 0.0)))
        ang_diff = abs((float(afp.get("orientation_deg", 0.0)) - float(expected.get("orientation_deg", 0.0)) + 180.0) % 360.0 - 180.0)
        if pose_dx > 0.05 or pose_dy > 0.05 or ang_diff > 0.25:
            findings.append(AttributionFinding(
                "L1", "L1_COURTYARD_TAMPERED", "FAIL", ref,
                f"dx={pose_dx:.3f},dy={pose_dy:.3f},drot={ang_diff:.2f}", "pose_match", "mm/deg",
                f"Footprint '{ref}' fixed pose altered: delta=({pose_dx:.3f},{pose_dy:.3f}) mm, rotation={ang_diff:.2f} deg.",
                location_mm=[afp["x_mm"], afp["y_mm"]],
            ))
            continue
        exp_cy_map = expected.get("courtyards", {})
        act_cy_map = afp.get("courtyards", {})
        for cy_layer, exp_rings in exp_cy_map.items():
            ref_g = _rings_to_geom(exp_rings)
            if ref_g is None:
                continue
            act_g = _rings_to_geom(act_cy_map.get(cy_layer, []))
            if act_g is None or act_g.is_empty:
                findings.append(AttributionFinding(
                    "L1", "L1_COURTYARD_TAMPERED", "FAIL", ref, f"missing_{cy_layer}", cy_layer, "mm2",
                    f"Locked courtyard '{cy_layer}' on footprint '{ref}' was deleted.",
                    location_mm=[afp["x_mm"], afp["y_mm"]],
                ))
                continue
            sym_diff = round(float(ref_g.symmetric_difference(act_g).area), 4)
            hausdorff = round(float(ref_g.hausdorff_distance(act_g)), 4)
            if sym_diff > 0.25 or hausdorff > 0.15:
                findings.append(AttributionFinding(
                    "L1", "L1_COURTYARD_TAMPERED", "FAIL", ref, sym_diff, 0.25, "mm2",
                    f"Locked courtyard '{cy_layer}' on footprint '{ref}' deviated from reference "
                    f"(sym_diff={sym_diff:.3f} mm^2, hausdorff={hausdorff:.3f} mm).",
                    location_mm=[afp["x_mm"], afp["y_mm"]],
                ))
    return findings


def _check_v04_extended_preservation(
    geom: dict[str, Any],
    ref_manifest: dict[str, Any],
    pcb_path: Path,
    *,
    allow_zone_definition_changes: bool = False,
) -> list[AttributionFinding]:
    """v0.4 Integrity.design_preservation extensions.

    Compares fixed footprint pose/geometry, stackup signature, copper-pour *definitions*
    (not refill state) and project/DRC rule file hashes when the reference manifest carries
    the extended v0.4 fields. Historical v0.2.2 manifests lack them and are handled by the
    legacy parity checks plus the pose check in _check_reference_courtyard_parity.
    """
    findings: list[AttributionFinding] = []

    def _bad(target: str, msg: str, loc: list[float] | None = None) -> None:
        findings.append(AttributionFinding(
            "INTEGRITY", "INTEGRITY_DESIGN_PRESERVATION", "FAIL", target, "tampered", "match_reference",
            "design", msg, location_mm=loc,
        ))

    actual_fp = extract_reference_manifest(geom, extended=True).get("footprint_geometry", {})
    ref_fp = ref_manifest.get("footprint_geometry")
    if isinstance(ref_fp, dict):
        for ref in sorted(set(ref_fp) | set(actual_fp)):
            exp, act = ref_fp.get(ref), actual_fp.get(ref)
            if exp is None:
                loc = [act["x_mm"], act["y_mm"]] if act else None
                _bad(ref, f"Unexpected footprint '{ref}' added to submission (design preservation).", loc)
                continue
            if act is None:
                _bad(ref, f"Required footprint '{ref}' missing from submission (design preservation).")
                continue
            for key in ("footprint", "layer"):
                if exp.get(key) != act.get(key):
                    _bad(ref, f"Footprint '{ref}' {key} changed from {exp.get(key)!r} to {act.get(key)!r}.")
            if (abs(float(exp.get("x_mm", 0.0)) - float(act.get("x_mm", 0.0))) > 0.05
                    or abs(float(exp.get("y_mm", 0.0)) - float(act.get("y_mm", 0.0))) > 0.05):
                _bad(ref, f"Footprint '{ref}' moved from ({exp.get('x_mm')},{exp.get('y_mm')}) to ({act.get('x_mm')},{act.get('y_mm')}).")
            d_rot = abs((float(exp.get("orientation_deg", 0.0)) - float(act.get("orientation_deg", 0.0)) + 180.0) % 360.0 - 180.0)
            if d_rot > 0.25:
                _bad(ref, f"Footprint '{ref}' rotation changed by {d_rot:.2f} deg.")
            # KiCad permits multiple physical pads with the same logical number.
            expected_pads = exp.get("pads", [])
            actual_pads = act.get("pads", [])
            if Counter(p["pad"] for p in expected_pads) != Counter(p["pad"] for p in actual_pads):
                _bad(ref, f"Footprint '{ref}' pad numbers or multiplicities changed.")
                continue

            def matches(ep: dict[str, Any], ap: dict[str, Any]) -> bool:
                for key, tol in (("x_mm", 0.05), ("y_mm", 0.05), ("w_mm", 0.02), ("h_mm", 0.02),
                                 ("drill_mm", 0.02), ("drill_x_mm", 0.02), ("drill_y_mm", 0.02)):
                    if not _is_finite_number(ep.get(key)) or abs(float(ep[key]) - float(ap[key])) > tol:
                        return False
                if not _is_finite_number(ep.get("orientation_deg")):
                    return False
                rotation = abs((float(ep["orientation_deg"]) - float(ap["orientation_deg"]) + 180) % 360 - 180)
                return rotation <= 0.25 and all(ep.get(key) == ap[key] for key in
                    ("pad", "shape", "is_th", "is_npth", "layer_set"))

            actual_by_number = {}
            for j, pad in enumerate(actual_pads):
                actual_by_number.setdefault(pad["pad"], []).append(j)
            graph = nx.Graph()
            left = [("expected", i) for i in range(len(expected_pads))]
            graph.add_nodes_from(left)
            for i, ep in enumerate(expected_pads):
                for j in actual_by_number[ep["pad"]]:
                    if matches(ep, actual_pads[j]):
                        graph.add_edge(left[i], ("actual", j))
            assigned = nx.bipartite.maximum_matching(graph, top_nodes=left) if left else {}
            for node, ep in zip(left, expected_pads):
                if node not in assigned:
                    _bad(f"{ref}.{ep['pad']}", "Fixed pad geometry or orientation changed.",
                         [ep["x_mm"], ep["y_mm"]])

    ref_stack = ref_manifest.get("stackup")
    if isinstance(ref_stack, dict):
        if int(geom.get("copper_layers", -1)) != int(ref_stack.get("copper_layers", -2)):
            _bad("stackup", f"Copper layer count changed ({ref_stack.get('copper_layers')} -> {geom.get('copper_layers')}).")
        actual_t = float(geom.get("board_thickness_mm", 0.0))
        ref_t = float(ref_stack.get("board_thickness_mm", 0.0))
        if ref_t > 0 and abs(actual_t - ref_t) > 0.05:
            _bad("stackup", f"Board thickness changed ({ref_t} -> {actual_t} mm).")

    if not allow_zone_definition_changes and isinstance(ref_manifest.get("copper_zones"), list):
        actual_zones = extract_reference_manifest(geom, extended=True).get("copper_zones", [])
        if actual_zones != ref_manifest["copper_zones"]:
            _bad("copper_zones", "Copper-pour/zone definitions changed (re-fill is allowed, redrawing outlines or nets is not).")

    if isinstance(ref_manifest.get("rule_files_sha256"), dict):
        ref_rules = ref_manifest["rule_files_sha256"]
        actual_rules: dict[str, str] = {}
        for suffix in (".kicad_dru", ".kicad_pro"):
            sib = pcb_path.with_suffix(suffix)
            if sib.is_file():
                actual_rules[suffix] = hashlib.sha256(sib.read_bytes()).hexdigest()
        for name in sorted(set(ref_rules) | set(actual_rules)):
            if name not in actual_rules:
                _bad(name, f"Required DRC/project rule file '{name}' missing from submission.")
            elif name not in ref_rules:
                _bad(name, f"Unexpected DRC/project rule file '{name}' injected into submission.")
            elif actual_rules[name] != ref_rules[name]:
                _bad(name, f"DRC/project rule file '{name}' altered (hash mismatch).")
    return findings


def _check_l2_fab_annular_ring(geom: dict[str, Any], min_annular_ring_mm: float) -> list[AttributionFinding]:
    """L2 Fab: verify minimum copper annular ring on every via and plated through-hole (PTH) pad."""
    findings: list[AttributionFinding] = []
    worst_ar = None
    worst_meta = None
    for v in geom.get("vias", []):
        drill = float(v.get("drill_mm", 0.0))
        diam = float(v.get("diameter_mm", 0.0))
        if drill <= 0:
            continue
        ar = round((diam - drill) / 2.0, 4)
        if ar < min_annular_ring_mm - 1e-4:
            if worst_ar is None or ar < worst_ar:
                worst_ar = ar
                worst_meta = (v.get("net_name") or "*", f"via (diam={diam}mm, drill={drill}mm)", [v["x_mm"], v["y_mm"]])
    for p in geom.get("pads", []):
        if not p.get("is_th") or p.get("is_npth"):
            continue
        drill = float(p.get("drill_mm", 0.0))
        if drill <= 0:
            continue
        pad_min = min(float(p["w_mm"]), float(p["h_mm"]))
        ar = round((pad_min - drill) / 2.0, 4)
        if ar < min_annular_ring_mm - 1e-4:
            if worst_ar is None or ar < worst_ar:
                worst_ar = ar
                worst_meta = (
                    p.get("net_name") or p.get("ref") or "*",
                    f"PTH pad {p['ref']}.{p['pad']} (size={pad_min}mm, drill={drill}mm)",
                    [p["x_mm"], p["y_mm"]],
                )
    if worst_ar is not None and worst_meta is not None:
        net_label, desc, loc = worst_meta
        findings.append(AttributionFinding(
            "L2_FAB", "L2_FAB_MIN_ANNULAR_RING", "FAIL", net_label, worst_ar, min_annular_ring_mm, "mm",
            f"Minimum annular ring {worst_ar:.4f} mm on {desc} is below fab capability {min_annular_ring_mm} mm.",
            location_mm=loc,
        ))
    return findings


def _check_l2_fab_drill_to_copper(geom: dict[str, Any], min_drill_to_copper_mm: float) -> list[AttributionFinding]:
    """L2 Fab: verify minimum drill-hole-wall to non-same-net (and non-self) copper clearance across spanned layers."""
    all_cu_layers = {"F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "In5.Cu", "In6.Cu"}
    drills: list[dict[str, Any]] = []
    for idx, v in enumerate(geom.get("vias", [])):
        if float(v.get("drill_mm", 0.0)) > 0:
            drills.append({
                "obj_id": ("via", idx),
                "kind": "via",
                "label": f"via({v.get('net_name') or '*'})",
                "net_code": int(v["net_code"]),
                "is_npth": False,
                "x_mm": float(v["x_mm"]),
                "y_mm": float(v["y_mm"]),
                "drill_mm": float(v["drill_mm"]),
                "drill_x_mm": float(v["drill_mm"]),
                "drill_y_mm": float(v["drill_mm"]),
                "drill_shape": "circle",
                "orientation_deg": 0.0,
                "layers": all_cu_layers,
            })
    for idx, p in enumerate(geom.get("pads", [])):
        if float(p.get("drill_mm", 0.0)) > 0:
            drills.append({
                "obj_id": ("pad", idx),
                "kind": "npth" if p.get("is_npth") else "pth",
                "label": f"{p['ref']}.{p['pad']}",
                "net_code": 0 if p.get("is_npth") else int(p["net_code"]),
                "is_npth": bool(p.get("is_npth", False)),
                "x_mm": float(p["x_mm"]),
                "y_mm": float(p["y_mm"]),
                "drill_mm": float(p["drill_mm"]),
                "drill_x_mm": float(p.get("drill_x_mm", p["drill_mm"])),
                "drill_y_mm": float(p.get("drill_y_mm", p["drill_mm"])),
                "drill_shape": str(p.get("drill_shape", "circle")),
                "orientation_deg": float(p.get("orientation_deg", 0.0)),
                "layers": all_cu_layers,
            })
    if not drills:
        return []

    # Collect copper items by layer: (obj_id, net_code, label, geom, bounds)
    copper_by_layer: dict[str, list[tuple[tuple[str, int], int, str, Any, tuple[float, float, float, float]]]] = {}
    for idx, tr in enumerate(geom.get("tracks", [])):
        if float(tr.get("length_mm", 0.0)) <= 0:
            continue
        g = LineString([(tr["x1"], tr["y1"]), (tr["x2"], tr["y2"])]).buffer(max(float(tr["width_mm"]) / 2.0, 0.005), cap_style=1)
        copper_by_layer.setdefault(tr["layer"], []).append((("track", idx), int(tr["net_code"]), f"track({tr.get('net_name') or '*'})", g, g.bounds))
    for idx, p in enumerate(geom.get("pads", [])):
        if p.get("is_npth"):
            continue
        g = _pad_polygon(p, margin=0.0)
        b = g.bounds
        for ly in p.get("layer_set", []):
            copper_by_layer.setdefault(ly, []).append((("pad", idx), int(p["net_code"]), f"pad({p['ref']}.{p['pad']})", g, b))
    for idx, v in enumerate(geom.get("vias", [])):
        g = Point(v["x_mm"], v["y_mm"]).buffer(max(float(v["diameter_mm"]) / 2.0, 0.05))
        b = g.bounds
        for ly in all_cu_layers:
            copper_by_layer.setdefault(ly, []).append((("via", idx), int(v["net_code"]), f"via({v.get('net_name') or '*'})", g, b))
    for idx, z in enumerate(geom.get("zones", [])):
        if z.get("is_keepout"):
            continue
        zg = _zone_geometry(z)
        if zg is None:
            continue
        b = zg.bounds
        for ly in z.get("layers", []):
            copper_by_layer.setdefault(ly, []).append((("zone", idx), int(z["net_code"]), f"zone({z.get('net_name') or '*'})", zg, b))

    pad_tol = min_drill_to_copper_mm + 0.05
    worst_d = None
    worst_info = None
    for d in drills:
        hg = _drill_hole_polygon(d)
        hb = hg.bounds
        for ly in d["layers"]:
            for c_obj_id, nc, clabel, cg, cb in copper_by_layer.get(ly, ()):
                # Never compare a drill hole against its own physical pad/via copper barrel (P1-2 fix: handles un-netted PTH).
                if c_obj_id == d["obj_id"]:
                    continue
                if not d["is_npth"] and d["net_code"] > 0 and nc == d["net_code"]:
                    continue
                if (
                    hb[2] + pad_tol < cb[0]
                    or cb[2] + pad_tol < hb[0]
                    or hb[3] + pad_tol < cb[1]
                    or cb[3] + pad_tol < hb[1]
                ):
                    continue
                dist = round(float(hg.distance(cg)), 4)
                if dist < min_drill_to_copper_mm - 1e-4:
                    if worst_d is None or dist < worst_d:
                        worst_d = dist
                        worst_info = (d["label"], clabel, ly, [d["x_mm"], d["y_mm"]])

    if worst_d is not None and worst_info is not None:
        dlabel, clabel, ly, loc = worst_info
        return [AttributionFinding(
            "L2_FAB", "L2_FAB_DRILL_TO_COPPER", "FAIL", dlabel, worst_d, min_drill_to_copper_mm, "mm",
            f"Drill-to-copper clearance {worst_d:.4f} mm between {dlabel} and {clabel} on {ly} "
            f"is below fab capability {min_drill_to_copper_mm} mm.",
            location_mm=loc,
        )]
    return []


def _check_l2_fab_solder_mask_sliver(geom: dict[str, Any], min_mask_sliver_mm: float) -> list[AttributionFinding]:
    """L2 Fab: detect thin solder-mask webs (< min_mask_sliver_mm) or different-net mask bridges between pads."""
    default_exp = float(geom.get("solder_mask_expansion_mm", 0.05))
    pad_tol = min_mask_sliver_mm + 0.05
    worst_web = None
    worst_info = None

    for mask_layer in ("F.Mask", "B.Mask"):
        openings = []
        for p in geom.get("pads", []):
            mlayers = p.get("mask_layers")
            if mlayers is None:
                # Fallback for mock geometry dicts without explicit mask_layers
                cu_layers = set(p.get("layer_set", []))
                on_layer = ("F.Cu" in cu_layers) if mask_layer == "F.Mask" else ("B.Cu" in cu_layers)
            else:
                on_layer = mask_layer in mlayers
            if not on_layer:
                continue
            margin = max(0.0, float(p.get("mask_margin_mm", default_exp)))
            og = _pad_polygon(p, margin=margin)
            openings.append((p, og, og.bounds))

        n = len(openings)
        for i in range(n):
            p1, g1, b1 = openings[i]
            for j in range(i + 1, n):
                p2, g2, b2 = openings[j]
                if (
                    b1[2] + pad_tol < b2[0]
                    or b2[2] + pad_tol < b1[0]
                    or b1[3] + pad_tol < b2[1]
                    or b2[3] + pad_tol < b1[1]
                ):
                    continue
                web = round(float(g1.distance(g2)), 4)
                same_net = int(p1.get("net_code", 0)) > 0 and int(p1.get("net_code", 0)) == int(p2.get("net_code", 0))
                # Violation if: (a) narrow sliver 0 < web < min_mask_sliver_mm, OR (b) merged bridge between different-net pads
                if (0.0 < web < min_mask_sliver_mm - 1e-4) or (web <= 1e-4 and not same_net):
                    if worst_web is None or web < worst_web:
                        worst_web = web
                        mx = round((p1["x_mm"] + p2["x_mm"]) / 2.0, 3)
                        my = round((p1["y_mm"] + p2["y_mm"]) / 2.0, 3)
                        worst_info = (f"{p1['ref']}.{p1['pad']}<->{p2['ref']}.{p2['pad']}", mask_layer, [mx, my])

    if worst_web is not None and worst_info is not None:
        pair_label, mlayer, loc = worst_info
        kind = "solder-mask bridge (0 mm web)" if worst_web <= 1e-4 else f"solder-mask sliver ({worst_web:.4f} mm web)"
        return [AttributionFinding(
            "L2_FAB", "L2_FAB_SOLDER_MASK_SLIVER", "FAIL", pair_label, worst_web, min_mask_sliver_mm, "mm",
            f"Solder mask defect on {mlayer} between {pair_label}: {kind} below fab minimum {min_mask_sliver_mm} mm.",
            location_mm=loc,
        )]
    return []


_IGNORED_REFDES_RE = re.compile(r"^(?:REF\*+|REF|G\*\*\*|LOGO.*|#.*|FID.*)$", re.IGNORECASE)
_MIN_TWO_PIN_REF_RE = re.compile(r"^(?:R|C|L|FB|D|LED|F|U|IC)\d+$", re.IGNORECASE)
_TRANSISTOR_REF_RE = re.compile(r"^Q\d+$", re.IGNORECASE)


def _is_ignored_refdes(ref: str) -> bool:
    """Return True only for KiCad graphical/unannotated placeholders (never numbered components like REF1)."""
    return (not ref) or bool(_IGNORED_REFDES_RE.match(ref))


def _check_l1_refdes_and_pin_integrity(geom: dict[str, Any]) -> list[AttributionFinding]:
    """L1 Integrity (v0.3.1): enforce unique reference designators and minimum electrical pin counts."""
    findings: list[AttributionFinding] = []
    footprints = geom.get("footprints", [])
    pads = geom.get("pads", [])

    ref_counts: Counter[str] = Counter()
    for fp in footprints:
        ref = str(fp.get("ref") or "").strip()
        if _is_ignored_refdes(ref):
            continue
        ref_counts[ref] += 1

    for ref, cnt in sorted(ref_counts.items()):
        if cnt > 1:
            findings.append(AttributionFinding(
                "L1", "L1_DUPLICATE_REFDES", "FAIL", ref, cnt, 1, "footprints",
                f"Duplicate component reference designator '{ref}' appears {cnt} times on the board (must be unique).",
            ))

    pads_by_ref: dict[str, list[dict[str, Any]]] = {}
    for p in pads:
        if p.get("is_npth"):
            continue
        pref = str(p.get("ref") or "").strip()
        if pref:
            pads_by_ref.setdefault(pref, []).append(p)

    for fp in footprints:
        ref = str(fp.get("ref") or "").strip()
        if _is_ignored_refdes(ref) or ref_counts[ref] > 1:
            continue
        fp_pads = pads_by_ref.get(ref, [])
        distinct_pins = {str(p.get("pad") or "").strip() for p in fp_pads if str(p.get("pad") or "").strip()}
        eff_pin_count = len(distinct_pins) if distinct_pins else len(fp_pads)
        if _MIN_TWO_PIN_REF_RE.match(ref) and eff_pin_count < 2:
            findings.append(AttributionFinding(
                "L1", "L1_PIN_INTEGRITY", "FAIL", ref, eff_pin_count, 2, "pins",
                f"Component '{ref}' has only {eff_pin_count} electrical pin(s) (minimum 2 required).",
                location_mm=[fp["x_mm"], fp["y_mm"]] if "x_mm" in fp and "y_mm" in fp else None,
            ))
        elif _TRANSISTOR_REF_RE.match(ref) and eff_pin_count < 3:
            findings.append(AttributionFinding(
                "L1", "L1_PIN_INTEGRITY", "FAIL", ref, eff_pin_count, 3, "pins",
                f"Transistor '{ref}' has only {eff_pin_count} electrical pin(s) (minimum 3 required).",
                location_mm=[fp["x_mm"], fp["y_mm"]] if "x_mm" in fp and "y_mm" in fp else None,
            ))

    return findings


def _merge_collinear_segments(
    segs: list[tuple[float, float, float, float, str]],
    *,
    angle_tol_deg: float = 0.5,
    dist_tol_mm: float = 0.025,
    gap_tol_mm: float = 0.025,
) -> list[tuple[float, float, float, float, float, float, float, str]]:
    """Merge collinear, overlapping, duplicate, and contiguous straight segments into maximal disjoint runs.

    Prevents adversarial collinear splitting (e.g. splitting 0.005 mm before a 90° corner or duplicating a
    segment to fake a degree>=3 T-junction) from bypassing L2_FAB_TRACK_ANGLE while preserving true geometry.
    Returns tuples: (x1, y1, x2, y2, ux, uy, length_mm, net_name).
    """
    cos_tol = math.cos(math.radians(angle_tol_deg))
    # Each cluster: [x0, y0, ux, uy, [(t_lo, t_hi, nn), ...]]
    clusters: list[list[Any]] = []
    for x1, y1, x2, y2, nn in segs:
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        if length <= 1e-6:
            continue
        ux, uy = dx / length, dy / length
        # Canonicalize direction to upper/right half-plane
        if ux < -1e-9 or (abs(ux) <= 1e-9 and uy < 0.0):
            ux, uy = -ux, -uy

        placed = False
        for cl in clusters:
            x0, y0, cux, cuy, items = cl
            if abs(ux * cux + uy * cuy) < cos_tol:
                continue
            # Perpendicular signed distances of both endpoints from anchor line (x0, y0) + t*(cux, cuy)
            d1 = abs(-(x1 - x0) * cuy + (y1 - y0) * cux)
            d2 = abs(-(x2 - x0) * cuy + (y2 - y0) * cux)
            if d1 <= dist_tol_mm and d2 <= dist_tol_mm:
                t1 = (x1 - x0) * cux + (y1 - y0) * cuy
                t2 = (x2 - x0) * cux + (y2 - y0) * cuy
                items.append((min(t1, t2), max(t1, t2), nn))
                placed = True
                break
        if not placed:
            t2 = (x2 - x1) * ux + (y2 - y1) * uy
            clusters.append([x1, y1, ux, uy, [(min(0.0, t2), max(0.0, t2), nn)]])

    merged: list[tuple[float, float, float, float, float, float, float, str]] = []
    for x0, y0, cux, cuy, items in clusters:
        items.sort(key=lambda iv: (iv[0], iv[1]))
        cur_lo, cur_hi, cur_nn = items[0]
        for lo, hi, nn in items[1:]:
            if lo <= cur_hi + gap_tol_mm:
                if hi > cur_hi:
                    cur_hi = hi
            else:
                seg_len = cur_hi - cur_lo
                if seg_len > 1e-4:
                    merged.append((
                        x0 + cur_lo * cux, y0 + cur_lo * cuy,
                        x0 + cur_hi * cux, y0 + cur_hi * cuy,
                        cux, cuy, seg_len, cur_nn,
                    ))
                cur_lo, cur_hi, cur_nn = lo, hi, nn
        seg_len = cur_hi - cur_lo
        if seg_len > 1e-4:
            merged.append((
                x0 + cur_lo * cux, y0 + cur_lo * cuy,
                x0 + cur_hi * cux, y0 + cur_hi * cuy,
                cux, cuy, seg_len, cur_nn,
            ))
    return merged


TRACK_ANGLE_CRAFT_POLICY = {
    "policy": "track-angle-craft-v1",
    "hard_gate": False,
    "threshold_deg": 135.0,
    "normal": {"severity": "soft", "penalty_points": 2},
    "high_speed_or_diff": {"severity": "hard", "penalty_points": 10},
    "score_formula": "max(0, 100 - (2 * soft_violations + 10 * hard_violations))",
}


def _collect_track_angle_violations(
    geom: dict[str, Any],
    min_interior_angle_deg: float = 135.0,
    angle_tol_deg: float = 1.0,
) -> list[dict[str, Any]]:
    """Return every free-straight-track bend below the threshold with its exact location."""
    tracks = geom.get("tracks", [])
    if not tracks:
        return []
    vertex_tol = 0.025
    dir_dedup_cos = math.cos(math.radians(2.0))
    arc_endpoints_by_nl: dict[tuple[int, str], list[tuple[float, float]]] = {}
    raw_segs_by_nl: dict[tuple[int, str], list[tuple[float, float, float, float, str]]] = {}
    for tr in tracks:
        nc = int(tr.get("net_code", 0))
        ly = str(tr.get("layer", ""))
        x1, y1 = float(tr["x1"]), float(tr["y1"])
        x2, y2 = float(tr["x2"]), float(tr["y2"])
        if tr.get("is_arc"):
            arc_endpoints_by_nl.setdefault((nc, ly), []).extend([(x1, y1), (x2, y2)])
            continue
        if math.hypot(x2 - x1, y2 - y1) <= 1e-6:
            continue
        nn = str(tr.get("net_name") or f"net_{nc}")
        raw_segs_by_nl.setdefault((nc, ly), []).append((x1, y1, x2, y2, nn))

    pads_by_net_layer: dict[tuple[int, str], list[Any]] = {}
    for p in geom.get("pads", []):
        if p.get("is_npth"):
            continue
        pg = _pad_polygon(p, margin=0.05)
        nc = int(p.get("net_code", 0))
        for ly in p.get("layer_set", []):
            pads_by_net_layer.setdefault((nc, ly), []).append(pg)
    vias_by_net: dict[int, list[tuple[float, float, float]]] = {}
    for v in geom.get("vias", []):
        r = max(float(v.get("diameter_mm", 0.5)) / 2.0, 0.25) + 0.05
        vias_by_net.setdefault(int(v.get("net_code", 0)), []).append((float(v["x_mm"]), float(v["y_mm"]), r))

    threshold = min_interior_angle_deg - angle_tol_deg
    found: list[dict[str, Any]] = []
    for (nc, ly), raw_segs in raw_segs_by_nl.items():
        merged = _merge_collinear_segments(raw_segs, angle_tol_deg=0.5, dist_tol_mm=vertex_tol, gap_tol_mm=vertex_tol)
        if len(merged) < 2:
            continue
        cand_pts: list[tuple[float, float, str]] = []
        for x1, y1, x2, y2, _ux, _uy, _mlen, nn in merged:
            for px, py in ((x1, y1), (x2, y2)):
                if not any(math.hypot(px - cx, py - cy) <= vertex_tol for cx, cy, _ in cand_pts):
                    cand_pts.append((px, py, nn))
        arc_pts = arc_endpoints_by_nl.get((nc, ly), ())
        layer_pads = pads_by_net_layer.get((nc, ly), ())
        net_vias = vias_by_net.get(nc, ())
        for vx, vy, nn in cand_pts:
            if any(math.hypot(vx - ax, vy - ay) <= vertex_tol for ax, ay in arc_pts):
                continue
            distinct_dirs: list[tuple[float, float]] = []

            def _add_dir(dux: float, duy: float) -> None:
                if not any(dux * ex + duy * ey >= dir_dedup_cos for ex, ey in distinct_dirs):
                    distinct_dirs.append((dux, duy))

            for x1, y1, x2, y2, ux, uy, mlen, _mnn in merged:
                d_start = math.hypot(vx - x1, vy - y1)
                d_end = math.hypot(vx - x2, vy - y2)
                if d_start <= vertex_tol and d_end > vertex_tol:
                    _add_dir(ux, uy)
                elif d_end <= vertex_tol and d_start > vertex_tol:
                    _add_dir(-ux, -uy)
                elif mlen > 2.0 * vertex_tol:
                    t_proj = (vx - x1) * ux + (vy - y1) * uy
                    if vertex_tol < t_proj < mlen - vertex_tol:
                        perp = abs(-(vx - x1) * uy + (vy - y1) * ux)
                        if perp <= vertex_tol:
                            _add_dir(ux, uy)
                            _add_dir(-ux, -uy)
            if len(distinct_dirs) != 2:
                continue
            if any(pg.contains(Point(vx, vy)) for pg in layer_pads):
                continue
            (u1, v1), (u2, v2) = distinct_dirs[0], distinct_dirs[1]
            cos_t = max(-1.0, min(1.0, u1 * u2 + v1 * v2))
            ang = round(math.degrees(math.acos(cos_t)), 2)
            on_via = any(math.hypot(vx - via_x, vy - via_y) <= vr for via_x, via_y, vr in net_vias)
            if on_via:
                if ang < 89.0:
                    found.append({"angle_deg": ang, "net": nn, "layer": ly,
                                  "location_mm": [round(vx, 3), round(vy, 3)], "kind": "via_acute"})
                continue
            if ang < threshold:
                kind = "acute" if ang < 89.0 else ("right_angle" if ang <= 91.0 else "sharp_lt135")
                found.append({"angle_deg": ang, "net": nn, "layer": ly,
                              "location_mm": [round(vx, 3), round(vy, 3)], "kind": kind})
    return sorted(found, key=lambda x: (x["angle_deg"], x["net"], x["layer"], x["location_mm"]))


def evaluate_track_angle_craft(
    geom: dict[str, Any],
    *,
    high_speed_nets: set[str] | None = None,
    differential_nets: set[str] | None = None,
    min_interior_angle_deg: float = 135.0,
) -> dict[str, Any]:
    """v0.4 Craft grading for <135° bends; never affects S1 hard gates.

    Ordinary nets are soft (public count + deduction). High-speed and differential-pair nets
    are graded hard inside Craft so the continuous score penalizes them more, but this gate
    remains outside the S1 hard gate and S2 electrical report.
    """
    high_speed = set(high_speed_nets or ())
    differential = set(differential_nets or ())
    raw = _collect_track_angle_violations(geom, min_interior_angle_deg=min_interior_angle_deg)
    items: list[dict[str, Any]] = []
    for v in raw:
        is_hs_diff = v["net"] in high_speed or v["net"] in differential
        severity = "hard" if is_hs_diff else "soft"
        penalty = TRACK_ANGLE_CRAFT_POLICY["high_speed_or_diff" if is_hs_diff else "normal"]["penalty_points"]
        items.append({**v, "severity": severity, "penalty_points": penalty,
                      "reason": "HIGH_SPEED_OR_DIFF" if is_hs_diff else "ORDINARY_NET"})
    by_net: dict[str, int] = {}
    by_layer: dict[str, int] = {}
    for it in items:
        by_net[it["net"]] = by_net.get(it["net"], 0) + 1
        by_layer[it["layer"]] = by_layer.get(it["layer"], 0) + 1
    soft_n = sum(1 for it in items if it["severity"] == "soft")
    hard_n = sum(1 for it in items if it["severity"] == "hard")
    soft_deduction = soft_n * int(TRACK_ANGLE_CRAFT_POLICY["normal"]["penalty_points"])
    hard_deduction = hard_n * int(TRACK_ANGLE_CRAFT_POLICY["high_speed_or_diff"]["penalty_points"])
    deduction = soft_deduction + hard_deduction
    return {
        **TRACK_ANGLE_CRAFT_POLICY,
        "total_violations": len(items),
        "by_severity": {"soft": soft_n, "hard": hard_n},
        "by_net": dict(sorted(by_net.items())),
        "by_layer": dict(sorted(by_layer.items())),
        "soft_deduction_points": soft_deduction,
        "hard_deduction_points": hard_deduction,
        "deduction_points": deduction,
        "score_100": max(0, 100 - deduction),
        "violations": items,
    }


def _check_l2_fab_track_angle(
    geom: dict[str, Any],
    min_interior_angle_deg: float = 135.0,
    angle_tol_deg: float = 1.0,
) -> list[AttributionFinding]:
    """L2 Fab (v0.3.1): reject straight-track interior bend angles < 135 deg after collinear segment merging.

    Collinear/overlapping/contiguous straight segments on the same (net, layer) are merged into maximal
    runs BEFORE vertex and angle evaluation so collinear subdivision or segment duplication cannot bypass
    angle detection.

    Topology exemptions (no false positives on valid PCB routing):
      - Curved copper arcs (`is_arc=True` / PCB_ARC) and vertices incident to an arc endpoint are allowed.
      - Genuine T-junctions / multi-way branches (`>= 3` distinct outgoing directions, including a branch
        meeting the interior of a merged straight trunk) are allowed.
      - Pad-exit vertices (vertex within pad copper polygon + 0.05 mm on same net & layer) are allowed.
      - Via-centered layer transitions have degree 1 per layer (naturally exempt); same-layer degree-2
        vertices centered on a via only flag acute acid traps (< 89 deg).
    """
    tracks = geom.get("tracks", [])
    if not tracks:
        return []

    vertex_tol = 0.025  # mm
    dir_dedup_cos = math.cos(math.radians(2.0))

    arc_endpoints_by_nl: dict[tuple[int, str], list[tuple[float, float]]] = {}
    raw_segs_by_nl: dict[tuple[int, str], list[tuple[float, float, float, float, str]]] = {}
    for tr in tracks:
        nc = int(tr.get("net_code", 0))
        ly = str(tr.get("layer", ""))
        x1, y1 = float(tr["x1"]), float(tr["y1"])
        x2, y2 = float(tr["x2"]), float(tr["y2"])
        if tr.get("is_arc"):
            arc_endpoints_by_nl.setdefault((nc, ly), []).extend([(x1, y1), (x2, y2)])
            continue
        if math.hypot(x2 - x1, y2 - y1) <= 1e-6:
            continue
        nn = str(tr.get("net_name") or f"net_{nc}")
        raw_segs_by_nl.setdefault((nc, ly), []).append((x1, y1, x2, y2, nn))

    pads_by_net_layer: dict[tuple[int, str], list[Any]] = {}
    for p in geom.get("pads", []):
        if p.get("is_npth"):
            continue
        pg = _pad_polygon(p, margin=0.05)
        nc = int(p.get("net_code", 0))
        for ly in p.get("layer_set", []):
            pads_by_net_layer.setdefault((nc, ly), []).append(pg)

    vias_by_net: dict[int, list[tuple[float, float, float]]] = {}
    for v in geom.get("vias", []):
        r = max(float(v.get("diameter_mm", 0.5)) / 2.0, 0.25) + 0.05
        vias_by_net.setdefault(int(v.get("net_code", 0)), []).append((float(v["x_mm"]), float(v["y_mm"]), r))

    threshold = min_interior_angle_deg - angle_tol_deg
    violations: list[tuple[float, str, str, list[float], str]] = []

    for (nc, ly), raw_segs in raw_segs_by_nl.items():
        merged = _merge_collinear_segments(raw_segs, angle_tol_deg=0.5, dist_tol_mm=vertex_tol, gap_tol_mm=vertex_tol)
        if len(merged) < 2:
            continue

        # Collect deduplicated candidate vertices from merged segment endpoints
        cand_pts: list[tuple[float, float, str]] = []
        for x1, y1, x2, y2, _ux, _uy, _mlen, nn in merged:
            for px, py in ((x1, y1), (x2, y2)):
                if not any(math.hypot(px - cx, py - cy) <= vertex_tol for cx, cy, _ in cand_pts):
                    cand_pts.append((px, py, nn))

        arc_pts = arc_endpoints_by_nl.get((nc, ly), ())
        layer_pads = pads_by_net_layer.get((nc, ly), ())
        net_vias = vias_by_net.get(nc, ())

        for vx, vy, nn in cand_pts:
            # Skip vertices incident to a curved copper arc
            if any(math.hypot(vx - ax, vy - ay) <= vertex_tol for ax, ay in arc_pts):
                continue

            # Gather distinct outgoing unit directions from all maximal segments touching (vx, vy)
            distinct_dirs: list[tuple[float, float]] = []

            def _add_dir(dux: float, duy: float) -> None:
                if not any(dux * ex + duy * ey >= dir_dedup_cos for ex, ey in distinct_dirs):
                    distinct_dirs.append((dux, duy))

            for x1, y1, x2, y2, ux, uy, mlen, _mnn in merged:
                d_start = math.hypot(vx - x1, vy - y1)
                d_end = math.hypot(vx - x2, vy - y2)
                if d_start <= vertex_tol and d_end > vertex_tol:
                    _add_dir(ux, uy)
                elif d_end <= vertex_tol and d_start > vertex_tol:
                    _add_dir(-ux, -uy)
                elif mlen > 2.0 * vertex_tol:
                    # Check whether (vx, vy) lands strictly on the interior of this merged trunk (true T-junction)
                    t_proj = (vx - x1) * ux + (vy - y1) * uy
                    if vertex_tol < t_proj < mlen - vertex_tol:
                        perp = abs(-(vx - x1) * uy + (vy - y1) * ux)
                        if perp <= vertex_tol:
                            _add_dir(ux, uy)
                            _add_dir(-ux, -uy)

            if len(distinct_dirs) != 2:
                continue

            pt = Point(vx, vy)
            if any(pg.contains(pt) for pg in layer_pads):
                continue

            (u1, v1), (u2, v2) = distinct_dirs[0], distinct_dirs[1]
            cos_t = max(-1.0, min(1.0, u1 * u2 + v1 * v2))
            ang = round(math.degrees(math.acos(cos_t)), 2)

            on_via = any(math.hypot(vx - via_x, vy - via_y) <= vr for via_x, via_y, vr in net_vias)
            if on_via:
                if ang < 89.0:
                    violations.append((ang, nn, ly, [round(vx, 3), round(vy, 3)], "via_acute"))
                continue
            if ang < threshold:
                kind = "acute" if ang < 89.0 else ("right_angle" if ang <= 91.0 else "sharp_lt135")
                violations.append((ang, nn, ly, [round(vx, 3), round(vy, 3)], kind))

    if not violations:
        return []
    violations.sort(key=lambda item: item[0])
    worst_ang, worst_net, worst_layer, worst_loc, worst_kind = violations[0]
    return [AttributionFinding(
        "L2_FAB", "L2_FAB_TRACK_ANGLE", "FAIL", worst_net, worst_ang, min_interior_angle_deg, "deg",
        f"Found {len(violations)} sharp track bend(s) with interior angle < {min_interior_angle_deg:.0f} deg "
        f"(worst: {worst_ang:.2f} deg [{worst_kind}] on net '{worst_net}' layer {worst_layer} at {worst_loc}; "
        f"collinear segments merged; arcs, T-junctions, and pad exits excluded).",
        location_mm=worst_loc,
    )]


def _check_python_geometry_shorts(tracks: list[dict[str, Any]]) -> list[AttributionFinding]:
    """Independent Python/Shapely geometric cross-net short detector on same copper layer."""
    findings: list[AttributionFinding] = []
    by_layer: dict[str, list[tuple[int, str, Any, tuple[float, float]]]] = {}
    for tr in tracks:
        if tr["length_mm"] <= 0:
            continue
        geom = LineString([(tr["x1"], tr["y1"]), (tr["x2"], tr["y2"])]).buffer(max(tr["width_mm"] / 2.0 - 0.005, 0.001), cap_style=1)
        by_layer.setdefault(tr["layer"], []).append((tr["net_code"], tr["net_name"], geom, ((tr["x1"] + tr["x2"]) / 2, (tr["y1"] + tr["y2"]) / 2)))

    short_count = 0
    for layer, items in by_layer.items():
        n = len(items)
        for i in range(n):
            nc1, nn1, g1, pos1 = items[i]
            b1 = g1.bounds
            for j in range(i + 1, n):
                nc2, nn2, g2, _ = items[j]
                if nc1 == nc2:
                    continue
                b2 = g2.bounds
                if b1[2] < b2[0] or b2[2] < b1[0] or b1[3] < b2[1] or b2[3] < b1[1]:
                    continue
                if g1.intersects(g2):
                    short_count += 1
                    if short_count <= 10:
                        findings.append(AttributionFinding(
                            "L1", "L1_GEOM_CROSS_NET_SHORT", "FAIL", f"{nn1}<->{nn2}", 0.0, ">0.0", "mm",
                            f"Direct copper overlap between net '{nn1}' and '{nn2}' on layer {layer}.",
                            location_mm=[round(pos1[0], 3), round(pos1[1], 3)],
                        ))
    return findings


def _check_python_connectivity(geom: dict[str, Any]) -> list[AttributionFinding]:
    """Independent graph-based connectivity verifier using accurate pad boxes, tracks, vias, and filled zones."""
    findings: list[AttributionFinding] = []
    pads_by_net: dict[int, list[dict[str, Any]]] = {}
    for p in geom["pads"]:
        if p["net_code"] > 0:
            pads_by_net.setdefault(p["net_code"], []).append(p)

    tracks_by_net: dict[int, list[dict[str, Any]]] = {}
    for tr in geom["tracks"]:
        if tr["net_code"] > 0:
            tracks_by_net.setdefault(tr["net_code"], []).append(tr)

    vias_by_net: dict[int, list[dict[str, Any]]] = {}
    for v in geom["vias"]:
        if v["net_code"] > 0:
            vias_by_net.setdefault(v["net_code"], []).append(v)

    zones_by_net: dict[int, list[tuple[set[str], Any]]] = {}
    for z in geom["zones"]:
        if not z["is_keepout"] and z["net_code"] > 0:
            zg = _zone_geometry(z)
            if zg is not None:
                zones_by_net.setdefault(z["net_code"], []).append((set(z["layers"]), zg))

    for nc, net_pads in pads_by_net.items():
        if len(net_pads) < 2:
            continue
        net_name = net_pads[0]["net_name"]
        G = nx.Graph()
        nodes: list[tuple[str, set[str], Any]] = []
        for idx, p in enumerate(net_pads):
            nid = f"pad_{idx}"
            G.add_node(nid)
            nodes.append((nid, set(p["layer_set"]), _pad_polygon(p, margin=0.05)))
        for idx, tr in enumerate(tracks_by_net.get(nc, [])):
            nid = f"tr_{idx}"
            G.add_node(nid)
            g = LineString([(tr["x1"], tr["y1"]), (tr["x2"], tr["y2"])]).buffer(max(tr["width_mm"] / 2.0, 0.05) + 0.03)
            nodes.append((nid, {tr["layer"]}, g))
        for idx, v in enumerate(vias_by_net.get(nc, [])):
            nid = f"via_{idx}"
            G.add_node(nid)
            all_layers = {"F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "In5.Cu", "In6.Cu"}
            nodes.append((nid, all_layers, Point(v["x_mm"], v["y_mm"]).buffer(max(v["diameter_mm"] / 2.0, 0.15) + 0.05)))
        for idx, (zlayers, zpoly) in enumerate(zones_by_net.get(nc, [])):
            nid = f"zone_{idx}"
            G.add_node(nid)
            nodes.append((nid, zlayers, zpoly))

        for i in range(len(nodes)):
            id1, l1, g1 = nodes[i]
            b1 = g1.bounds
            for j in range(i + 1, len(nodes)):
                id2, l2, g2 = nodes[j]
                if not (l1 & l2):
                    continue
                b2 = g2.bounds
                if b1[2] < b2[0] or b2[2] < b1[0] or b1[3] < b2[1] or b2[3] < b1[1]:
                    continue
                if g1.intersects(g2):
                    G.add_edge(id1, id2)

        pad_nodes = [f"pad_{i}" for i in range(len(net_pads))]
        comps = [c for c in nx.connected_components(G) if any(x in c for x in pad_nodes)]
        if len(comps) > 1:
            findings.append(AttributionFinding(
                "L1", "L1_NET_DISCONNECTED", "FAIL", net_name, len(comps), 1, "connected_components",
                f"Net '{net_name}' pads split into {len(comps)} disconnected islands in independent Python graph check.",
            ))
    return findings


def _compute_kcl_effective_resistance_ohm(
    trs: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    net_pads: list[dict[str, Any]],
    t_mm: float,
    source_ref: str | None = None,
    load_ref: str | None = None,
) -> float:
    """Compute DC effective resistance (Ohms) via KCL nodal conductance (handles parallel branches properly)."""
    if not trs:
        return float("inf")

    def snap(x: float, y: float, layer: str) -> tuple[int, int, str]:
        return (round(x * 10), round(y * 10), layer)  # 0.1 mm merge grid

    # Build conductance graph: nodes are (x_snap, y_snap, layer)
    G = nx.Graph()
    for tr in trs:
        if tr["length_mm"] <= 1e-4 or tr["width_mm"] <= 1e-4:
            continue
        u = snap(tr["x1"], tr["y1"], tr["layer"])
        v = snap(tr["x2"], tr["y2"], tr["layer"])
        if u == v:
            continue
        r = COPPER_RHO_OHM_MM * tr["length_mm"] / (tr["width_mm"] * t_mm)
        g_cond = 1.0 / max(r, 1e-9)
        if G.has_edge(u, v):
            G[u][v]["g"] += g_cond  # Parallel conductance adds!
        else:
            G.add_edge(u, v, g=g_cond)

    # Connect vias across copper layers (~1 mOhm per via barrel)
    layers_present = {tr["layer"] for tr in trs}
    for v in vias:
        vnodes = [snap(v["x_mm"], v["y_mm"], ly) for ly in layers_present]
        for i in range(len(vnodes) - 1):
            G.add_edge(vnodes[i], vnodes[i + 1], g=1000.0)

    if G.number_of_nodes() < 2:
        return 0.0

    # Map pads to nearest graph node on matching layer
    all_nodes = list(G.nodes())
    def nearest_node(p: dict[str, Any]) -> Any:
        best, best_d = None, float("inf")
        pset = set(p["layer_set"])
        for nd in all_nodes:
            if nd[2] not in pset:
                continue
            d = math.hypot(nd[0] / 10.0 - p["x_mm"], nd[1] / 10.0 - p["y_mm"])
            if d < best_d:
                best_d, best = d, nd
        return best

    pad_nodes = [(p["ref"], nearest_node(p)) for p in net_pads]
    pad_nodes = [(r, nd) for r, nd in pad_nodes if nd is not None]
    if len(pad_nodes) < 2:
        return sum(COPPER_RHO_OHM_MM * t["length_mm"] / max(t["width_mm"] * t_mm, 1e-6) for t in trs)

    def r_between(n_src: Any, n_dst: Any) -> float:
        if n_src == n_dst or not nx.has_path(G, n_src, n_dst):
            return 0.0 if n_src == n_dst else float("inf")
        comp = list(nx.node_connected_component(G, n_src))
        idx = {nd: i for i, nd in enumerate(comp)}
        m = len(comp)
        L = np.zeros((m, m), dtype=float)
        for u, v, data in G.subgraph(comp).edges(data=True):
            iu, iv = idx[u], idx[v]
            g = data["g"]
            L[iu, iu] += g
            L[iv, iv] += g
            L[iu, iv] -= g
            L[iv, iu] -= g
        # Ground n_dst (remove row/col of n_dst) and inject 1A at n_src
        dst_i = idx[n_dst]
        keep = [i for i in range(m) if i != dst_i]
        L_red = L[np.ix_(keep, keep)]
        rhs = np.zeros(len(keep), dtype=float)
        src_pos = keep.index(idx[n_src])
        rhs[src_pos] = 1.0
        try:
            v_sol = np.linalg.solve(L_red, rhs)
            return float(max(0.0, v_sol[src_pos]))
        except np.linalg.LinAlgError:
            return float("inf")

    if source_ref and load_ref:
        srcs = [nd for r, nd in pad_nodes if r == source_ref]
        dsts = [nd for r, nd in pad_nodes if r == load_ref]
        if srcs and dsts:
            return r_between(srcs[0], dsts[0])

    # Default: worst-case (maximum) two-terminal effective resistance among pads on the net
    worst_r = 0.0
    for i in range(len(pad_nodes)):
        for j in range(i + 1, len(pad_nodes)):
            r_ij = r_between(pad_nodes[i][1], pad_nodes[j][1])
            if r_ij < float("inf") and r_ij > worst_r:
                worst_r = r_ij
    return worst_r


def _evaluate_layer3_electrical(geom: dict[str, Any], spec: dict[str, Any] | None) -> tuple[str, list[AttributionFinding], dict[str, Any]]:
    """Evaluate Layer 3 Electrical Physics Proxy Checks (Fail-Closed & Geometry-Invariant)."""
    findings: list[AttributionFinding] = []
    if not spec:
        findings.append(AttributionFinding(
            "L3", "L3_SPEC_MISSING", "INDETERMINATE", "*", "no_electrical_spec", "spec_required", "enum",
            "Board lacks electrical specification (current/edge-rate/stackup/voltage); L3 electrical correctness is INDETERMINATE (reported as interval).",
        ))
        return "INDETERMINATE", findings, {"decidable_checks": 0, "failed_checks": 0, "indeterminate_checks": 1}

    stackup = spec.get("stackup") or {}
    # v0.4: never silently default electrical stackup quantities. Missing values make every
    # dependent check INDETERMINATE instead of entering formulas as fabricated numbers.
    raw_copper_oz = stackup.get("copper_oz")
    raw_er = stackup.get("er")
    raw_h_mm = stackup.get("dielectric_h_mm")
    copper_oz = float(raw_copper_oz) if _is_finite_number(raw_copper_oz) and float(raw_copper_oz) > 0 else None
    er = float(raw_er) if _is_finite_number(raw_er) and float(raw_er) > 1 else None
    h_mm = float(raw_h_mm) if _is_finite_number(raw_h_mm) and float(raw_h_mm) > 0 else None
    legacy_ref_layer = stackup.get("ref_plane_layer")
    legacy_ref_net = stackup.get("ref_plane_net")
    ref_layer = legacy_ref_layer or "UNMAPPED"
    ref_net = legacy_ref_net or "GND"
    t_mm = (copper_oz * OZ_TO_MM) if copper_oz is not None else None
    # Per-layer reference map: v0.4 S2 shape (list under `references`) or old-spec extension
    # (`layer_references`: {signal_layer: {plane_layer, plane_net}}). No single global fallback
    # is allowed on multi-layer signal routes.
    ref_map: dict[str, tuple[str, str]] = {}
    if isinstance(stackup.get("references"), list):
        for r in stackup["references"]:
            if isinstance(r, dict) and r.get("signal_layer") and r.get("plane_layer"):
                ref_map[str(r["signal_layer"])] = (str(r["plane_layer"]), str(r.get("plane_net") or "GND"))
    if isinstance(stackup.get("layer_references"), dict):
        for sig, r in stackup["layer_references"].items():
            if isinstance(r, dict) and r.get("plane_layer"):
                ref_map[str(sig)] = (str(r["plane_layer"]), str(r.get("plane_net") or "GND"))
    legacy_ref_layer = stackup.get("ref_plane_layer")
    legacy_ref_net = str(stackup.get("ref_plane_net") or "GND")

    def _reference_for_layer(signal_layer: str) -> tuple[str, str] | None:
        """Resolve an explicit per-layer reference.

        A legacy single global ref_plane_layer is only tolerated when the whole board has
        one single signal routing layer; it is never copied across a multi-layer board.
        """
        if signal_layer in ref_map:
            return ref_map[signal_layer]
        used_signal_layers = {str(t.get("layer")) for t in geom.get("tracks", [])}
        if legacy_ref_layer and len(used_signal_layers) == 1 and signal_layer in used_signal_layers:
            return str(legacy_ref_layer), legacy_ref_net
        return None

    tracks_by_net: dict[str, list[dict[str, Any]]] = {}
    for tr in geom["tracks"]:
        tracks_by_net.setdefault(tr["net_name"], []).append(tr)
    vias_by_net: dict[str, list[dict[str, Any]]] = {}
    for v in geom["vias"]:
        vias_by_net.setdefault(v["net_name"], []).append(v)
    pads_by_net: dict[str, list[dict[str, Any]]] = {}
    for p in geom["pads"]:
        if p["net_name"]:
            pads_by_net.setdefault(p["net_name"], []).append(p)

    # Effective reference-plane geometry, resolved separately for every (layer, net).
    copper_keepouts: dict[str, list[Any]] = {}
    for z in geom["zones"]:
        if z.get("is_keepout") and z.get("keepout_copper"):
            shape = _zone_geometry(z)
            if shape is not None:
                for layer in z["layers"]:
                    copper_keepouts.setdefault(layer, []).append(shape)
    # Explicit scenario-wide plane slots are separate from KiCad layer-specific keepouts.
    split_slots = [box(*bounds) for bounds in stackup.get("plane_split_slots_mm", [])]
    plane_cache: dict[tuple[str, str], Any | None] = {}

    def _ref_plane(layer: str, net: str) -> Any | None:
        key = (layer, net)
        if key in plane_cache:
            return plane_cache[key]
        polys = [
            zg for z in geom["zones"]
            if (not z["is_keepout"]) and z["net_name"] == net and layer in z["layers"]
            for zg in [_zone_geometry(z, filled_layer=layer)] if zg is not None
        ]
        g = unary_union(polys) if polys else None
        exclusions = copper_keepouts.get(layer, []) + split_slots
        if g is not None and exclusions:
            g = g.difference(unary_union(exclusions))
        plane_cache[key] = g
        return g

    decidable = 0
    failed = 0
    indeterminate = 0
    metrics: dict[str, Any] = {"ampacity": [], "ir_drop": [], "impedance": [], "return_path": [], "decoupling": [], "hv_clearance": [], "crosstalk": []}

    # --- E1: IPC-2221 Ampacity Proxy & KCL Nodal IR Drop ---
    for pspec in spec.get("power_nets", []):
        net = pspec["net"]
        raw_current = pspec.get("current_a")
        i_amps = float(raw_current) if _is_finite_number(raw_current) else None
        max_dt = float(pspec["max_delta_t_c"]) if _is_finite_number(pspec.get("max_delta_t_c")) and float(pspec["max_delta_t_c"]) > 0 else None
        max_ir_v = float(pspec["max_ir_drop_v"]) if _is_finite_number(pspec.get("max_ir_drop_v")) and float(pspec["max_ir_drop_v"]) > 0 else None
        trs = tracks_by_net.get(net, [])
        npads = pads_by_net.get(net, [])
        if i_amps is None or i_amps <= 0:
            decidable += 1
            indeterminate += 1
            findings.append(AttributionFinding("L3", "E1_CURRENT_INVALID", "INDETERMINATE", net, str(pspec.get("current_a")), ">0", "A", f"Power net '{net}' has invalid required current; cannot evaluate."))
            continue

        if not npads:
            decidable += 1
            failed += 1
            findings.append(AttributionFinding("L3", "E1_POWER_NET_MISSING", "FAIL", net, "missing_net", net, "net", f"Declared power net '{net}' is missing from board pads (fail-closed)."))
            continue

        if not trs:
            has_zone = any((not z["is_keepout"]) and z["net_name"] == net for z in geom["zones"])
            if has_zone:
                # v0.4 FIX: a same-net pour is not proof of current capacity or a validated
                # DC path. Pure-pour ampacity and IR-drop are both INDETERMINATE (never PASS,
                # and IR-drop is not silently skipped).
                decidable += 2
                indeterminate += 2
                metrics["ampacity"].append({
                    "net": net, "required_a": i_amps, "status": "INDETERMINATE",
                    "reason": "POUR_WITHOUT_TRACKS_NO_VALIDATED_MODEL",
                })
                metrics["ir_drop"].append({
                    "net": net, "required_a": i_amps, "status": "INDETERMINATE",
                    "reason": "POUR_WITHOUT_TRACKS_NO_VALIDATED_MODEL",
                })
                findings.append(AttributionFinding(
                    "L3", "E1_AMPACITY_IPC2221_PROXY", "INDETERMINATE", net, "copper_pour_only", i_amps, "A",
                    f"Power net '{net}' is carried only by copper pour with no routed tracks; pure-pour ampacity lacks a validated neck/current-spread model (no PASS).",
                ))
                findings.append(AttributionFinding(
                    "L3", "E1_IR_DROP", "INDETERMINATE", net, "copper_pour_only", max_ir_v if max_ir_v is not None else "required", "V",
                    f"Power net '{net}' has no routed tracks for the KCL resistance graph; IR-drop cannot be evaluated or skipped (INDETERMINATE).",
                ))
                continue
            decidable += 2
            failed += 2
            findings.append(AttributionFinding("L3", "E1_AMPACITY_IPC2221_PROXY", "FAIL", net, 0.0, i_amps, "A", f"Power net '{net}' ({i_amps}A) has no copper tracks or pour."))
            findings.append(AttributionFinding("L3", "E1_IR_DROP", "FAIL", net, "no_copper", max_ir_v if max_ir_v is not None else "required", "V", f"Power net '{net}' has no routed copper path; IR-drop cannot be met (fail-closed)."))
            continue

        min_w = min(t["width_mm"] for t in trs)
        internal = any(t["layer"].startswith("In") for t in trs)

        # Ampacity depends on copper thickness and delta-T budget; no silent defaults.
        decidable += 1
        if copper_oz is None:
            indeterminate += 1
            metrics["ampacity"].append({"net": net, "required_a": i_amps, "min_width_mm": min_w, "status": "INDETERMINATE", "reason": "MISSING_STACKUP_COPPER_OZ"})
            findings.append(AttributionFinding("L3", "E1_AMPACITY_IPC2221_PROXY", "INDETERMINATE", net, "missing_copper_oz", i_amps, "A", f"Power net '{net}' ampacity cannot be evaluated: stackup.copper_oz is missing or invalid (no silent 1.0 oz default)."))
        elif max_dt is None:
            indeterminate += 1
            metrics["ampacity"].append({"net": net, "required_a": i_amps, "min_width_mm": min_w, "copper_oz": copper_oz, "status": "INDETERMINATE", "reason": "MISSING_MAX_DELTA_T"})
            findings.append(AttributionFinding("L3", "E1_AMPACITY_IPC2221_PROXY", "INDETERMINATE", net, "missing_max_delta_t_c", i_amps, "A", f"Power net '{net}' ampacity cannot be evaluated: power_nets[].max_delta_t_c is missing or invalid."))
        else:
            i_cap = round(ipc2221_max_current_a(min_w, copper_oz=copper_oz, delta_t_c=max_dt, internal=internal), 3)
            metrics["ampacity"].append({
                "net": net, "required_a": i_amps, "min_width_mm": min_w, "copper_oz": copper_oz,
                "capacity_a_ipc2221_proxy": i_cap, "status": "EVALUATED",
            })
            if i_cap < i_amps:
                failed += 1
                findings.append(AttributionFinding(
                    "L3", "E1_AMPACITY_IPC2221_PROXY", "FAIL", net, i_cap, i_amps, "A",
                    f"IPC-2221 ampacity proxy violation on '{net}': min width {min_w} mm ({copper_oz} oz) supports {i_cap} A (ΔT≤{max_dt}°C) < required {i_amps} A.",
                    location_mm=[trs[0]["x1"], trs[0]["y1"]],
                ))
            else:
                findings.append(AttributionFinding("L3", "E1_AMPACITY_IPC2221_PROXY", "PASS", net, i_cap, i_amps, "A", f"Net '{net}' IPC-2221 proxy ampacity {i_cap} A >= {i_amps} A."))

        # KCL IR drop depends on copper thickness (t_mm) and an explicit voltage budget.
        decidable += 1
        if t_mm is None:
            indeterminate += 1
            metrics["ir_drop"].append({"net": net, "required_a": i_amps, "status": "INDETERMINATE", "reason": "MISSING_STACKUP_COPPER_OZ"})
            findings.append(AttributionFinding("L3", "E1_IR_DROP", "INDETERMINATE", net, "missing_copper_oz", max_ir_v if max_ir_v is not None else "required", "V", f"Power net '{net}' IR drop cannot be evaluated: stackup.copper_oz is missing or invalid (no silent 1.0 oz default)."))
            continue
        r_eff = _compute_kcl_effective_resistance_ohm(
            trs, vias_by_net.get(net, []), npads, t_mm,
            source_ref=pspec.get("source_ref"), load_ref=pspec.get("load_ref"),
        )
        ir_drop = round(i_amps * r_eff, 4) if r_eff < float("inf") else 999.0
        if max_ir_v is None:
            indeterminate += 1
            metrics["ir_drop"].append({"net": net, "required_a": i_amps, "kcl_r_eff_ohm": round(r_eff, 4), "ir_drop_v": ir_drop, "status": "INDETERMINATE", "reason": "MISSING_MAX_IR_DROP_V"})
            findings.append(AttributionFinding("L3", "E1_IR_DROP", "INDETERMINATE", net, ir_drop, "missing_max_ir_drop_v", "V", f"Power net '{net}' KCL IR drop computed ({ir_drop} V) but power_nets[].max_ir_drop_v is missing or invalid; cannot pass/fail."))
        else:
            metrics["ir_drop"].append({"net": net, "required_a": i_amps, "kcl_r_eff_ohm": round(r_eff, 4), "ir_drop_v": ir_drop, "max_ir_drop_v": max_ir_v, "status": "EVALUATED"})
            if ir_drop > max_ir_v:
                failed += 1
                findings.append(AttributionFinding(
                    "L3", "E1_IR_DROP", "FAIL", net, ir_drop, max_ir_v, "V",
                    f"KCL nodal DC IR drop violation on '{net}': {ir_drop} V > budget {max_ir_v} V (R_eff={r_eff:.4f} Ω at {i_amps} A).",
                ))
            else:
                findings.append(AttributionFinding("L3", "E1_IR_DROP", "PASS", net, ir_drop, max_ir_v, "V", f"Net '{net}' KCL IR drop {ir_drop} V <= {max_ir_v} V."))

    # --- E2 & E3: Geometry-Invariant Return-Path Continuity + Controlled Impedance ---
    for hspec in spec.get("high_speed_nets", []):
        net = hspec["net"]
        edge_ns = float(hspec.get("edge_rate_ns", 1.0))
        target_z0 = hspec.get("target_z0_ohm")
        z0_tol_pct = float(hspec.get("z0_tolerance_pct", 15.0))
        require_ref = bool(hspec.get("require_solid_ref_plane", edge_ns <= 2.0))
        trs = tracks_by_net.get(net, [])
        npads = pads_by_net.get(net, [])

        if not npads or not trs:
            decidable += 1
            failed += 1
            findings.append(AttributionFinding("L3", "E2_HS_NET_MISSING", "FAIL", net, 0, ">=1", "segments", f"Declared high-speed net '{net}' is missing or unrouted (fail-closed)."))
            if target_z0 is not None:
                decidable += 1
                indeterminate += 1
                findings.append(AttributionFinding("L3", "E3_IMPEDANCE_MISMATCH", "INDETERMINATE", net, "unrouted_net", target_z0, "Ohm", f"Impedance on '{net}' cannot be evaluated because the declared net is unrouted."))
            continue

        # R1: per-layer return-path projection onto that layer's explicitly resolved reference plane.
        if require_ref:
            decidable += 1
            per_layer: list[dict[str, Any]] = []
            total_l = 0.0
            uncovered_total = 0.0
            definite_split = False
            missing_layers: list[str] = []
            missing_plane_layers: list[str] = []
            layers_present = sorted({tr["layer"] for tr in trs if tr.get("length_mm", 0) > 0})
            for ly in layers_present:
                lines = [LineString([(tr["x1"], tr["y1"]), (tr["x2"], tr["y2"])]) for tr in trs if tr["layer"] == ly and tr["length_mm"] > 0]
                if not lines:
                    continue
                merged = unary_union(lines)
                layer_total = float(merged.length)
                total_l += layer_total
                ref = _reference_for_layer(ly)
                if ref is None:
                    missing_layers.append(ly)
                    per_layer.append({"signal_layer": ly, "status": "INDETERMINATE", "reason": "MISSING_LAYER_REFERENCE_MAP",
                                      "total_merged_length_mm": round(layer_total, 3), "uncovered_mm": None})
                    continue
                plane_layer, plane_net = ref
                ref_geom = _ref_plane(plane_layer, plane_net)
                if ref_geom is None:
                    missing_plane_layers.append(ly)
                    per_layer.append({"signal_layer": ly, "ref_layer": plane_layer, "ref_net": plane_net,
                                      "status": "INDETERMINATE", "reason": "MISSING_REFERENCE_COPPER",
                                      "total_merged_length_mm": round(layer_total, 3), "uncovered_mm": None})
                    continue
                uncovered_l = float(merged.difference(ref_geom).length)
                uncovered_total += uncovered_l
                cov = round(100.0 * max(0.0, layer_total - uncovered_l) / max(layer_total, 1e-6), 2)
                if uncovered_l > 0.5:
                    definite_split = True
                per_layer.append({"signal_layer": ly, "ref_layer": plane_layer, "ref_net": plane_net,
                                  "status": "FAIL" if uncovered_l > 0.5 else "PASS",
                                  "total_merged_length_mm": round(layer_total, 3),
                                  "uncovered_mm": round(uncovered_l, 3), "coverage_pct": cov})
            if definite_split:
                failed += 1
                findings.append(AttributionFinding(
                    "L3", "E2_RETURN_PATH_SPLIT", "FAIL", net, round(uncovered_total, 3), 0.5, "mm_unreferenced",
                    f"High-speed net '{net}' (edge {edge_ns} ns) has >= {uncovered_total:.3f} mm (geometry-merged, per-layer projected) without solid reference copper on at least one layer; see per_layer metrics.",
                ))
            elif missing_layers or missing_plane_layers:
                indeterminate += 1
                reasons = []
                if missing_layers:
                    reasons.append(f"missing per-layer reference mapping for {missing_layers}")
                if missing_plane_layers:
                    reasons.append(f"missing filled reference-plane copper for signal layers {missing_plane_layers}")
                findings.append(AttributionFinding(
                    "L3", "E2_RETURN_PATH_SPLIT", "INDETERMINATE", net, "reference_data_incomplete", ">=95%", "%",
                    f"High-speed net '{net}' return path cannot be determined: " + "; ".join(reasons) + " (no global single-layer fallback).",
                ))
            else:
                coverage_pct = round(100.0 * max(0.0, total_l - uncovered_total) / max(total_l, 1e-6), 2)
                findings.append(AttributionFinding(
                    "L3", "E2_RETURN_PATH_SPLIT", "PASS", net, coverage_pct, ">=95%", "%",
                    f"Net '{net}' per-layer return path coverage {coverage_pct}% across {len(per_layer)} signal layer(s).",
                ))
            metrics["return_path"].append({
                "net": net, "edge_rate_ns": edge_ns,
                "status": "FAIL" if definite_split else ("INDETERMINATE" if (missing_layers or missing_plane_layers) else "PASS"),
                "ref_layers": [e.get("ref_layer") for e in per_layer],
                "total_merged_length_mm": round(total_l, 3),
                "uncovered_mm": round(uncovered_total, 3) if not (missing_layers or missing_plane_layers) else None,
                "coverage_pct": round(100.0 * max(0.0, total_l - uncovered_total) / max(total_l, 1e-6), 2) if not (missing_layers or missing_plane_layers) else None,
                "per_layer": per_layer,
            })

        # E3: Characteristic Impedance Z0 requires explicit h_mm, er, and copper thickness t_mm.
        if target_z0 is not None:
            decidable += 1
            missing_stack = [k for k, v in (("dielectric_h_mm", h_mm), ("er", er), ("copper_oz", copper_oz)) if v is None]
            if missing_stack or not _is_finite_number(target_z0) or float(target_z0) <= 0:
                indeterminate += 1
                metrics["impedance"].append({
                    "net": net, "target_z0_ohm": target_z0, "status": "INDETERMINATE",
                    "reason": "MISSING_STACKUP:" + ",".join(missing_stack) if missing_stack else "INVALID_TARGET_Z0",
                    "h_mm": h_mm, "er": er, "copper_oz": copper_oz,
                })
                findings.append(AttributionFinding(
                    "L3", "E3_IMPEDANCE_MISMATCH", "INDETERMINATE", net, "missing_or_invalid_stackup", target_z0, "Ohm",
                    f"Impedance on '{net}' cannot be evaluated: missing/invalid {', '.join(missing_stack) if missing_stack else 'target_z0_ohm'} (no silent stackup defaults).",
                ))
            else:
                worst_dev_pct = 0.0
                worst_z0 = 0.0
                worst_w = 0.0
                for tr in trs:
                    z0 = stripline_z0_ohm(tr["width_mm"], b_mm=2.0 * h_mm, er=er, t_mm=t_mm) if tr["layer"].startswith("In") else microstrip_z0_ohm(tr["width_mm"], h_mm=h_mm, er=er, t_mm=t_mm)
                    dev = abs(z0 - float(target_z0)) / float(target_z0) * 100.0
                    if dev >= worst_dev_pct:
                        worst_dev_pct = round(dev, 2)
                        worst_z0 = z0
                        worst_w = tr["width_mm"]
                metrics["impedance"].append({"net": net, "target_z0_ohm": target_z0, "computed_z0_ohm": worst_z0, "width_mm": worst_w, "h_mm": h_mm, "er": er, "deviation_pct": worst_dev_pct, "status": "EVALUATED"})
                if worst_dev_pct > z0_tol_pct:
                    failed += 1
                    findings.append(AttributionFinding(
                        "L3", "E3_IMPEDANCE_MISMATCH", "FAIL", net, worst_z0, f"{target_z0}±{z0_tol_pct}%", "Ohm",
                        f"Impedance mismatch on '{net}': width {worst_w} mm on H={h_mm} mm (εr={er}) yields Z0={worst_z0} Ω ({worst_dev_pct}% off target {target_z0} Ω).",
                    ))
                else:
                    findings.append(AttributionFinding("L3", "E3_IMPEDANCE_MISMATCH", "PASS", net, worst_z0, f"{target_z0}±{z0_tol_pct}%", "Ohm", f"Net '{net}' Z0={worst_z0} Ω within {z0_tol_pct}% of {target_z0} Ω."))

    # --- E4: Pad-to-Pad Decoupling Loop Distance ---
    pads_by_ref: dict[str, list[dict[str, Any]]] = {}
    for p in geom["pads"]:
        pads_by_ref.setdefault(p["ref"], []).append(p)

    for dspec in spec.get("decoupling_checks", []):
        ic_ref = dspec["ic_ref"]
        cap_ref = dspec["cap_ref"]
        pwr_net = dspec.get("power_net")
        gnd_net = dspec.get("gnd_net", ref_net)
        max_dist = float(dspec.get("max_distance_mm", 8.0))
        decidable += 1
        ic_pads = pads_by_ref.get(ic_ref, [])
        cap_pads = pads_by_ref.get(cap_ref, [])
        if not ic_pads or not cap_pads:
            failed += 1
            findings.append(AttributionFinding("L3", "E4_DECOUPLING_MISSING", "FAIL", f"{ic_ref}/{cap_ref}", "missing", max_dist, "mm", f"Required decoupling pair ({ic_ref}, {cap_ref}) missing from board (fail-closed)."))
            continue

        # Measure actual power-pad to power-pad distance (plus GND pad loop if both present)
        if pwr_net:
            ic_p = [p for p in ic_pads if p["net_name"] == pwr_net]
            cap_p = [p for p in cap_pads if p["net_name"] == pwr_net]
        else:
            # Find shared non-GND power net between IC and cap
            cap_nets = {p["net_name"] for p in cap_pads if p["net_name"] and p["net_name"] != gnd_net}
            ic_p = [p for p in ic_pads if p["net_name"] in cap_nets]
            cap_p = [p for p in cap_pads if p["net_name"] in cap_nets]

        if not ic_p or not cap_p:
            failed += 1
            findings.append(AttributionFinding("L3", "E4_DECOUPLING_NET_MISSING", "FAIL", f"{ic_ref}/{cap_ref}", "no_shared_power_pad", max_dist, "mm", f"Decoupling cap {cap_ref} shares no power-net pad with {ic_ref} (fail-closed)."))
            continue

        pwr_dist = min(math.hypot(a["x_mm"] - b["x_mm"], a["y_mm"] - b["y_mm"]) for a in ic_p for b in cap_p)
        ic_g = [p for p in ic_pads if p["net_name"] == gnd_net]
        cap_g = [p for p in cap_pads if p["net_name"] == gnd_net]
        gnd_dist = min((math.hypot(a["x_mm"] - b["x_mm"], a["y_mm"] - b["y_mm"]) for a in ic_g for b in cap_g), default=None)
        dist = round(pwr_dist, 3)
        metrics["decoupling"].append({"ic_ref": ic_ref, "cap_ref": cap_ref, "power_pad_distance_mm": dist, "gnd_pad_distance_mm": round(gnd_dist, 3) if gnd_dist is not None else None, "max_distance_mm": max_dist})
        if dist > max_dist:
            failed += 1
            findings.append(AttributionFinding("L3", "E4_DECOUPLING_DISTANCE", "FAIL", f"{ic_ref}/{cap_ref}", dist, max_dist, "mm", f"Decoupling cap {cap_ref} power pad is {dist} mm from {ic_ref} power pad (limit {max_dist} mm)."))
        else:
            findings.append(AttributionFinding("L3", "E4_DECOUPLING_DISTANCE", "PASS", f"{ic_ref}/{cap_ref}", dist, max_dist, "mm", f"Decoupling pad-to-pad distance {dist} mm <= {max_dist} mm."))

    # --- E5a: High-Voltage Clearance (IPC-2221B, Fail-Closed on Missing Nets) ---
    for hv in spec.get("hv_clearance_checks", []):
        net_a = hv["net_a"]
        net_b = hv["net_b"]
        v_peak = float(hv["peak_voltage_v"])
        coated = bool(hv.get("coated", True))
        req_clr = float(hv.get("min_clearance_mm", ipc2221_min_clearance_mm(v_peak, coated=coated)))
        decidable += 1

        pa = pads_by_net.get(net_a, [])
        pb = pads_by_net.get(net_b, [])
        trs_a = tracks_by_net.get(net_a, [])
        trs_b = tracks_by_net.get(net_b, [])
        # P0-2 FIX: Fail CLOSED if either declared net is absent from board!
        if (not pa and not trs_a) or (not pb and not trs_b):
            failed += 1
            findings.append(AttributionFinding("L3", "E5_HV_NET_MISSING", "FAIL", f"{net_a}<->{net_b}", "missing_net", req_clr, "mm", f"Declared HV clearance net pair ({net_a}, {net_b}) missing from board (fail-closed)."))
            continue

        # Build per-layer copper polygons for both nets (tracks + pads)
        layers_a: dict[str, list[Any]] = {}
        layers_b: dict[str, list[Any]] = {}
        for ta in trs_a:
            layers_a.setdefault(ta["layer"], []).append(LineString([(ta["x1"], ta["y1"]), (ta["x2"], ta["y2"])]).buffer(ta["width_mm"] / 2.0))
        for p in pa:
            pg = _pad_polygon(p)
            for ly in p["layer_set"]:
                layers_a.setdefault(ly, []).append(pg)
        for tb in trs_b:
            layers_b.setdefault(tb["layer"], []).append(LineString([(tb["x1"], tb["y1"]), (tb["x2"], tb["y2"])]).buffer(tb["width_mm"] / 2.0))
        for p in pb:
            pg = _pad_polygon(p)
            for ly in p["layer_set"]:
                layers_b.setdefault(ly, []).append(pg)

        min_gap = float("inf")
        for ly in set(layers_a.keys()) & set(layers_b.keys()):
            ga = unary_union(layers_a[ly])
            gb = unary_union(layers_b[ly])
            d = float(ga.distance(gb))
            if d < min_gap:
                min_gap = d
        min_gap_val = round(min_gap, 4) if min_gap < float("inf") else 999.0
        metrics["hv_clearance"].append({"pair": f"{net_a}<->{net_b}", "peak_voltage_v": v_peak, "min_gap_mm": min_gap_val, "required_mm": req_clr})
        if min_gap_val < req_clr:
            failed += 1
            findings.append(AttributionFinding("L3", "E5_HV_CLEARANCE_IPC2221", "FAIL", f"{net_a}<->{net_b}", min_gap_val, req_clr, "mm", f"HV clearance violation ({v_peak}V): min spacing {min_gap_val} mm < IPC-2221B {req_clr} mm."))
        else:
            findings.append(AttributionFinding("L3", "E5_HV_CLEARANCE_IPC2221", "PASS", f"{net_a}<->{net_b}", min_gap_val, req_clr, "mm", f"HV clearance {min_gap_val} mm >= {req_clr} mm."))

    # --- E5b: Edge-Rate-Dependent Crosstalk NEXT Proxy (Fail-Closed & Subdivision-Invariant) ---
    for xt in spec.get("crosstalk_pairs", []):
        xt = xt if isinstance(xt, dict) else {}
        agg, vic = xt.get("aggressor"), xt.get("victim")
        required = {key: xt.get(key) for key in ("edge_rate_ns", "max_next_pct", "min_spacing_mm")}
        invalid = [key for key, val in required.items() if not _is_finite_number(val) or val <= 0]
        invalid += [key for key in ("aggressor", "victim")
                    if not isinstance(xt.get(key), str) or not xt[key].strip()]
        if h_mm is None:
            invalid.append("stackup.dielectric_h_mm")
        decidable += 1
        if invalid:
            indeterminate += 1
            metrics["crosstalk"].append({"pair": f"{agg}<->{vic}", "status": "INDETERMINATE",
                                         "reason": "MISSING_OR_INVALID_CROSSTALK_PARAMETERS",
                                         "parameters": invalid})
            findings.append(AttributionFinding("L3", "E5_CROSSTALK_NEXT_PROXY", "INDETERMINATE",
                f"{agg}<->{vic}", ", ".join(invalid), None, None,
                "Crosstalk proxy requires explicit, positive values for every model parameter."))
            continue
        edge_ns, max_next_pct, min_spacing_mm = map(float, required.values())

        trs_a = tracks_by_net.get(agg, [])
        trs_b = tracks_by_net.get(vic, [])
        if not pads_by_net.get(agg) or not pads_by_net.get(vic) or not trs_a or not trs_b:
            failed += 1
            findings.append(AttributionFinding("L3", "E5_CROSSTALK_NET_MISSING", "FAIL", f"{agg}<->{vic}", "missing_net", f"<={max_next_pct}%", "%", f"Declared crosstalk net pair ({agg}, {vic}) missing or unrouted (fail-closed)."))
            continue

        # Merge net traces per layer so coupled length & clearance are invariant to segment subdivision!
        l_sat_mm = max(0.5 * FR4_PROP_VEL_MM_PER_NS * edge_ns, 1e-3)
        coupled_len = 0.0
        min_center_d = float("inf")
        min_edge_sep = float("inf")
        avg_w = (sum(t["width_mm"] for t in trs_a) / len(trs_a) + sum(t["width_mm"] for t in trs_b) / len(trs_b)) / 2.0

        layers_shared = {t["layer"] for t in trs_a} & {t["layer"] for t in trs_b}
        for ly in layers_shared:
            la_merged = unary_union([LineString([(t["x1"], t["y1"]), (t["x2"], t["y2"])]) for t in trs_a if t["layer"] == ly and t["length_mm"] > 0])
            lb_merged = unary_union([LineString([(t["x1"], t["y1"]), (t["x2"], t["y2"])]) for t in trs_b if t["layer"] == ly and t["length_mm"] > 0])
            wa = max(t["width_mm"] for t in trs_a if t["layer"] == ly)
            wb = max(t["width_mm"] for t in trs_b if t["layer"] == ly)
            cd = float(la_merged.distance(lb_merged))
            ed = max(0.0, cd - (wa + wb) / 2.0)
            min_center_d = min(min_center_d, cd)
            min_edge_sep = min(min_edge_sep, ed)
            # Coupled length where edge separation < min_spacing_mm (center dist < min_spacing + (wa+wb)/2)
            thresh_center = min_spacing_mm + (wa + wb) / 2.0
            coupled_len += float(la_merged.intersection(lb_merged.buffer(thresh_center)).length)

        coupled_len = round(coupled_len, 3)
        min_edge_val = round(min_edge_sep, 3) if min_edge_sep < float("inf") else 999.0
        d_eff = max(min_center_d, avg_w) if min_center_d < float("inf") else 999.0
        # Standard microstrip backward crosstalk upper-bound proxy: NEXT = (1 / (1 + (D/H)^2)) * min(1, L_coupled / L_sat)
        kb_sat = 1.0 / (1.0 + (d_eff / max(h_mm, 1e-3)) ** 2)
        length_factor = min(1.0, coupled_len / l_sat_mm) if coupled_len > 0 else 0.0
        next_pct = round(100.0 * kb_sat * length_factor, 3)

        metrics["crosstalk"].append({
            "pair": f"{agg}<->{vic}", "edge_rate_ns": edge_ns, "l_sat_mm": round(l_sat_mm, 2),
            "coupled_mm": coupled_len, "min_edge_sep_mm": min_edge_val, "d_over_h": round(d_eff / max(h_mm, 1e-3), 3),
            "next_proxy_pct": next_pct, "max_next_pct": max_next_pct,
        })
        if next_pct > max_next_pct:
            failed += 1
            findings.append(AttributionFinding(
                "L3", "E5_CROSSTALK_NEXT_PROXY", "FAIL", f"{agg}<->{vic}", next_pct, max_next_pct, "%",
                f"Edge-rate crosstalk violation (t_r={edge_ns}ns, L_sat={l_sat_mm:.1f}mm): '{agg}'<->'{vic}' coupled {coupled_len} mm at {min_edge_val} mm gap -> NEXT proxy {next_pct}% > {max_next_pct}%.",
            ))
        else:
            findings.append(AttributionFinding(
                "L3", "E5_CROSSTALK_NEXT_PROXY", "PASS", f"{agg}<->{vic}", next_pct, max_next_pct, "%",
                f"Crosstalk NEXT proxy {next_pct}% <= {max_next_pct}% (t_r={edge_ns}ns, coupled {coupled_len} mm).",
            ))

    if decidable == 0:
        return "INDETERMINATE", findings, {
            "decidable_checks": 0, "failed_checks": 0, "indeterminate_checks": 1, "details": metrics,
        }

    # v0.4: definite FAIL dominates; otherwise any unresolved/undetermined required check keeps
    # the layer INDETERMINATE (never promote partial coverage to PASS).
    if failed > 0:
        l3_status = "FAIL"
    elif indeterminate > 0:
        l3_status = "INDETERMINATE"
    else:
        l3_status = "PASS"
    return l3_status, findings, {
        "decidable_checks": decidable,
        "failed_checks": failed,
        "indeterminate_checks": indeterminate,
        "details": metrics,
    }


def _compute_routing_metrics(geom: dict[str, Any]) -> dict[str, Any]:
    """Deterministic continuous construction metrics (never part of hard gates).

    Exposes via count and copper trace length overall and per net so routing strategies
    cannot hide excessive layer changes or detours behind a bare DRC pass.
    """
    by_net_acc: dict[str, dict[str, Any]] = {}

    def _slot(net: str) -> dict[str, Any]:
        return by_net_acc.setdefault(net, {"length_mm": 0.0, "via_count": 0, "track_count": 0})

    total_len = 0.0
    track_count = 0
    for tr in geom.get("tracks", []):
        net = str(tr.get("net_name") or "")
        if not net:
            continue
        dx = float(tr.get("x2", 0.0)) - float(tr.get("x1", 0.0))
        dy = float(tr.get("y2", 0.0)) - float(tr.get("y1", 0.0))
        length = float(tr.get("length_mm", 0.0)) if tr.get("is_arc") else math.hypot(dx, dy)
        if not math.isfinite(length) or length < 0:
            length = 0.0
        total_len += length
        track_count += 1
        slot = _slot(net)
        slot["length_mm"] += length
        slot["track_count"] += 1

    via_count = 0
    for v in geom.get("vias", []):
        net = str(v.get("net_name") or "")
        via_count += 1
        if net:
            _slot(net)["via_count"] += 1

    by_net = {
        net: {
            "length_mm": round(by_net_acc[net]["length_mm"], 3),
            "via_count": by_net_acc[net]["via_count"],
            "track_count": by_net_acc[net]["track_count"],
        }
        for net in sorted(by_net_acc)
    }
    return {
        "via_count": via_count,
        "total_trace_length_mm": round(total_len, 3),
        "track_count": track_count,
        "by_net": by_net,
        "hard_gate": False,
        "note": "Continuous construction metrics for visibility only; never affects S1 hard gates.",
    }


def drc_continuous_metrics(drc: dict[str, Any], pad_count: int | None) -> dict[str, Any]:
    """Raw KiCad severity-error entries normalized by the task's fixed pad count."""
    errors = drc.get("error_count")
    if drc.get("ok") is not True or type(errors) is not int or errors < 0:
        return {"error_count": None, "reference_pad_count": pad_count, "errors_per_pad": None}
    return {
        "error_count": errors,
        "reference_pad_count": pad_count,
        "errors_per_pad": errors / pad_count if pad_count else None,
    }


def evaluate_board(
    pcb_path: Path,
    task_id: str,
    task_version: str = "task-v0.2.0",
    electrical_spec: dict[str, Any] | None = None,
    reference_manifest: dict[str, Any] | None = None,
    fab_tier: str | None = None,
    fab_min_track_mm: float | None = None,
    fab_min_drill_mm: float | None = None,
    fab_min_annular_ring_mm: float | None = None,
    fab_min_drill_to_copper_mm: float | None = None,
    fab_min_mask_sliver_mm: float | None = None,
    schematic_parity: bool = False,
    expected_manifest_sha256: str | None = None,
    allow_copper_zone_changes: bool | None = None,
    *, in_sandbox: bool = False,
    reference_pad_count: int | None = None,
) -> dict[str, Any]:
    """Run Electrical Judge v0.4 (Integrity pre-gate + L1/L2 + Craft + L3).

    Integrity failures short-circuit capability verdicts to BLOCKED and remain separate from
    capability FAIL. Legacy S1 callers keep the same L1/L2 numeric/gate fields.
    """
    pcb_path = pcb_path.resolve()
    findings: list[AttributionFinding] = []
    selected_tier = fab_tier or (electrical_spec or {}).get("fab_tier") or "economy"
    tier_cfg = resolve_fab_tier(selected_tier)
    # P1-5 / P1-a FIX: Validate finiteness (reject NaN/Inf), positive range, and forbid loosening below billed fab_tier.
    eff_min_track_mm = _validate_fab_limit("fab_min_track_mm", fab_min_track_mm, float(tier_cfg["min_track_mm"]), tier_cfg["tier"])
    eff_min_drill_mm = _validate_fab_limit("fab_min_drill_mm", fab_min_drill_mm, float(tier_cfg["min_drill_mm"]), tier_cfg["tier"])
    eff_min_ar_mm = _validate_fab_limit("fab_min_annular_ring_mm", fab_min_annular_ring_mm, float(tier_cfg["min_annular_ring_mm"]), tier_cfg["tier"])
    eff_min_dtc_mm = _validate_fab_limit("fab_min_drill_to_copper_mm", fab_min_drill_to_copper_mm, float(tier_cfg["min_drill_to_copper_mm"]), tier_cfg["tier"])
    eff_min_mask_mm = _validate_fab_limit("fab_min_mask_sliver_mm", fab_min_mask_sliver_mm, float(tier_cfg["min_mask_sliver_mm"]), tier_cfg["tier"])
    fab_tier_meta = {
        "tier": tier_cfg["tier"],
        "label": tier_cfg["label"],
        "min_track_mm": eff_min_track_mm,
        "min_drill_mm": eff_min_drill_mm,
        "min_annular_ring_mm": eff_min_ar_mm,
        "min_drill_to_copper_mm": eff_min_dtc_mm,
        "min_mask_sliver_mm": eff_min_mask_mm,
        "tier_surcharge_usd": float(tier_cfg.get("tier_surcharge_usd", 0.0)),
    }

    geom = inspect_board_pcbnew(pcb_path, **({"in_sandbox": True} if in_sandbox else {}))
    if not geom.get("load_ok"):
        findings.append(AttributionFinding("L1", "L1_KICAD_LOAD_FAIL", "FAIL", "*", "error", "load_ok", "bool", str(geom.get("error"))))
        integrity_details = {
            "status": "BLOCKED",
            "checks": {
                "parse": {"status": "BLOCKED", "reason": str(geom.get("error"))},
                "design_preservation": {"status": "NOT_RUN"},
                "schematic_parity": {"status": "NOT_RUN"},
                "manifest": {"status": "NOT_RUN"},
            },
            "reasons": ["INTEGRITY_PARSE_FAILED"],
        }
        return {
            "bench_version": BENCH_VERSION,
            "schema_version": SCHEMA_VERSION_V04,
            "judge_version": JUDGE_V04_VERSION,
            "kicad_version": KICAD_VERSION_PIN,
            "verification_status": VERIFICATION_STATUS,
            "task_id": task_id,
            "task_version": task_version,
            "board_path": _rel_path(pcb_path),
            "integrity": "BLOCKED",
            "integrity_details": integrity_details,
            "hard_gates_status": "BLOCKED",
            "blocked": True,
            "blocked_reasons": ["INTEGRITY_PARSE_FAILED"],
            "report": {
                "schema": "nutpcb.s1_board_summary/1", "mode": "S1_BOARD_EVALUATION",
                "judge_version": JUDGE_V04_VERSION, "task": task_id, "scenario": task_version,
                "qualification": "APPROXIMATE", "integrity": "BLOCKED", "hard_gates": "BLOCKED",
                "original_l3": "BLOCKED", "s2_status": "BLOCKED",
                "counts": {"PASS": 0, "FAIL": 0, "BLOCKED": 1, "EVALUATOR_ERROR": 0},
            },
            "gates": {
                "kicad_raw_drc_passed": None,
                "l1_integrity_passed": False,
                "l2_fab_rules_passed": None,
                "l3_electrical_proxy": "BLOCKED",
                "l4_hardware_spot_check": "NOT_EXECUTED_IN_V0_SIM_ONLY",
            },
            "layers": {"L1_integrity": "BLOCKED", "L2_factory_drc": "BLOCKED", "L3_electrical_proxy": "BLOCKED", "L4_hardware_spot_check": "NOT_EXECUTED_IN_V0_SIM_ONLY"},
            "kicad_raw_drc_passed": None,
            "drc_passed": False,
            "electrical_passed": None,
            "joint_passed": None,
            "efdp_case": False,
            "routing_metrics": None,
            "continuous_metrics": {"routing": None, "drc": drc_continuous_metrics({}, reference_pad_count)},
            "findings": [asdict(f) for f in findings],
        }

    routing_metrics = _compute_routing_metrics(geom)

    # --- L1: Integrity, Closed Outline, Immutable Netlist Parity & Independent Topology ---
    l1_fail = False
    if geom["copper_layers"] > MAX_MAIN_LEADERBOARD_LAYERS:
        l1_fail = True
        findings.append(AttributionFinding("L1", "L1_EXCEEDS_MAX_LAYERS", "FAIL", "*", geom["copper_layers"], MAX_MAIN_LEADERBOARD_LAYERS, "layers", f"Copper layers {geom['copper_layers']} exceeds main leaderboard cap ({MAX_MAIN_LEADERBOARD_LAYERS})."))
    if not _check_closed_outline(geom):
        l1_fail = True
        findings.append(AttributionFinding("L1", "L1_OUTLINE_NOT_CLOSED", "FAIL", "*", geom["edge_cuts_segments"], "closed_loop", "primitives", "Board Edge.Cuts does not form a closed outline with positive area."))
    integrity_checks: dict[str, Any] = {
        "parse": {"status": "PASS"},
        "design_preservation": {"status": "NOT_APPLICABLE"},
        "schematic_parity": {"status": "NOT_APPLICABLE"},
        "manifest": {"status": "NOT_APPLICABLE"},
    }
    integrity_reasons: list[str] = []
    if reference_manifest is not None:
        manifest_errors = _validate_reference_manifest(reference_manifest)
        if manifest_errors:
            l1_fail = True
            findings.extend(manifest_errors)
            integrity_checks["manifest"] = {"status": "BLOCKED", "reason": "INVALID_REFERENCE_MANIFEST"}
            integrity_checks["design_preservation"] = {"status": "BLOCKED", "reason": "INVALID_REFERENCE_MANIFEST"}
            integrity_reasons.append("MANIFEST_INVALID")
        else:
            manifest_hash_ok = True
            if expected_manifest_sha256 is not None:
                actual_manifest_hash = manifest_canonical_sha256(reference_manifest)
                if actual_manifest_hash != expected_manifest_sha256:
                    manifest_hash_ok = False
                    msg = (f"Reference manifest SHA-256 mismatch: expected {expected_manifest_sha256}, "
                           f"got {actual_manifest_hash} (manifest hash tampering).")
                    f_hash = AttributionFinding("INTEGRITY", "INTEGRITY_MANIFEST_HASH", "FAIL", "*",
                                                actual_manifest_hash, expected_manifest_sha256, "sha256", msg)
                    findings.append(f_hash)
                    l1_fail = True
                    integrity_checks["manifest"] = {"status": "BLOCKED", "reason": "MANIFEST_HASH_MISMATCH"}
                    integrity_reasons.append("MANIFEST_HASH_MISMATCH")
                else:
                    integrity_checks["manifest"] = {"status": "PASS", "sha256": actual_manifest_hash}
            else:
                # Manifest structure is valid, but no independently pinned digest was supplied.
                integrity_checks["manifest"] = {"status": "PASS", "pinned": False}
            parity_findings = (
                _check_reference_netlist_parity(geom, reference_manifest)
                + _check_reference_outline_parity(geom, reference_manifest)
                + _check_reference_keepout_parity(geom, reference_manifest)
                + _check_reference_mounting_hole_parity(geom, reference_manifest)
                + _check_reference_courtyard_parity(geom, reference_manifest)
                + _check_v04_extended_preservation(
                    geom, reference_manifest, pcb_path,
                    allow_zone_definition_changes=(
                        bool(allow_copper_zone_changes) if allow_copper_zone_changes is not None
                        else str(task_version).lower().startswith("routing")
                    ),
                )
            )
            if parity_findings:
                l1_fail = True
                findings.extend(parity_findings)
                integrity_checks["design_preservation"] = {
                    "status": "BLOCKED",
                    "rules": sorted({f.rule_id for f in parity_findings}),
                }
                integrity_reasons.append("DESIGN_PRESERVATION_FAILED")
            else:
                integrity_checks["design_preservation"] = {"status": "PASS"}
    elif expected_manifest_sha256 is not None:
        l1_fail = True
        msg = "expected_manifest_sha256 supplied without a reference manifest (manifest hash cannot be verified)."
        findings.append(AttributionFinding("INTEGRITY", "INTEGRITY_MANIFEST_HASH", "FAIL", "*", "missing_manifest", expected_manifest_sha256, "sha256", msg))
        integrity_checks["manifest"] = {"status": "BLOCKED", "reason": "MISSING_REFERENCE_MANIFEST"}
        integrity_reasons.append("MANIFEST_MISSING")

    refdes_pin_findings = _check_l1_refdes_and_pin_integrity(geom)
    short_findings = _check_python_geometry_shorts(geom["tracks"])
    conn_findings = _check_python_connectivity(geom)
    if refdes_pin_findings or short_findings or conn_findings:
        l1_fail = True
    findings.extend(refdes_pin_findings)
    findings.extend(short_findings)
    findings.extend(conn_findings)

    min_tr_w = min((t["width_mm"] for t in geom["tracks"]), default=0.2)
    copper_oz = float((electrical_spec or {}).get("stackup", {}).get("copper_oz", 1.0))
    has_imp_spec = bool(electrical_spec and any(h.get("target_z0_ohm") for h in electrical_spec.get("high_speed_nets", [])))
    hs_angle_nets = {str(h.get("net")) for h in (electrical_spec or {}).get("high_speed_nets", []) if h.get("net")}
    diff_angle_nets: set[str] = set()
    for dp in (electrical_spec or {}).get("differential_pairs", []):
        if dp.get("p"):
            diff_angle_nets.add(str(dp["p"]))
        if dp.get("n"):
            diff_angle_nets.add(str(dp["n"]))
    cost_est = estimate_board_cost_frozen(
        copper_layers=geom["copper_layers"],
        area_cm2=geom["area_cm2"],
        footprints=geom["footprints"],
        min_track_mm=min_tr_w,
        copper_oz=copper_oz,
        impedance_controlled=has_imp_spec,
        fab_tier=tier_cfg["tier"],
    )
    l1_status = "FAIL" if l1_fail else "PASS"
    integrity_blocked = any(c.get("status") == "BLOCKED" for c in integrity_checks.values())

    # --- L2a: Strict KiCad 9.0.9 DRC (also supplies schematic parity evidence for integrity) ---
    drc = run_kicad_drc(pcb_path, fab_tier_rules=fab_tier_meta, strict_drc=True, schematic_parity=schematic_parity,
                        **({"in_sandbox": True} if in_sandbox else {}))
    raw_drc_findings: list[AttributionFinding] = []
    sp_ok = (not schematic_parity) or (
        drc.get("schematic_parity_checked") is True and drc.get("schematic_parity_error_count") == 0
    )
    kicad_raw_ok = bool(drc.get("ok") and drc.get("error_count") == 0 and drc.get("unconnected_count") == 0 and sp_ok)
    if not drc.get("ok"):
        raw_drc_findings.append(AttributionFinding("L2_RAW_DRC", "L2_DRC_EXEC_FAIL", "FAIL", "*", "exec_error", "ok", "bool", str(drc.get("stderr", ""))))
    else:
        for err in drc["errors"][:10]:
            raw_drc_findings.append(AttributionFinding("L2_RAW_DRC", f"L2_DRC_{err['type'].upper()}", "FAIL", "*", err["type"], 0, "errors", err["description"]))
        if drc["unconnected_count"] > 0:
            raw_drc_findings.append(AttributionFinding("L2_RAW_DRC", "L2_DRC_UNCONNECTED", "FAIL", "*", drc["unconnected_count"], 0, "unconnected", f"KiCad DRC reported {drc['unconnected_count']} unconnected items."))
        if schematic_parity and (not drc.get("schematic_parity_checked") or drc.get("schematic_parity_error_count") is None):
            raw_drc_findings.append(AttributionFinding("L2_RAW_DRC", "L2_DRC_SCHEMATIC_PARITY_MISSING", "FAIL", "*", "missing", 0, "errors", "KiCad DRC --schematic-parity was requested but parity output was missing (fail-closed)."))
        elif schematic_parity and (drc.get("schematic_parity_error_count") or 0) > 0:
            raw_drc_findings.append(AttributionFinding("L2_RAW_DRC", "L2_DRC_SCHEMATIC_PARITY", "FAIL", "*", drc["schematic_parity_error_count"], 0, "errors", f"KiCad DRC --schematic-parity reported {drc['schematic_parity_error_count']} parity error(s)."))

    if schematic_parity:
        if drc.get("ok") and drc.get("schematic_parity_checked") and (drc.get("schematic_parity_error_count") or 0) == 0:
            integrity_checks["schematic_parity"] = {"status": "PASS"}
        else:
            reason = ("PARITY_CHECK_MISSING" if drc.get("ok") and not drc.get("schematic_parity_checked")
                      else ("PARITY_ERRORS" if drc.get("ok") else "PARITY_TOOL_ERROR"))
            integrity_checks["schematic_parity"] = {
                "status": "BLOCKED", "reason": reason,
                "error_count": drc.get("schematic_parity_error_count") if drc.get("ok") else None,
            }
            integrity_reasons.append("SCHEMATIC_PARITY_FAILED")
    integrity_blocked = any(c.get("status") == "BLOCKED" for c in integrity_checks.values())

    if integrity_blocked or not drc.get("ok"):
        kicad_raw_ok = None

    l2_fab_ok = False
    track_angle_craft: dict[str, Any]
    l3_findings: list[AttributionFinding] = []
    l3_metrics: dict[str, Any] = {}

    if integrity_blocked:
        # Integrity / prerequisite failure short-circuits every downstream ability verdict:
        # report them as BLOCKED, never as a capability FAIL (and never a contestant zero score).
        if integrity_checks.get("schematic_parity", {}).get("status") == "NOT_APPLICABLE":
            integrity_checks["schematic_parity"] = {"status": "NOT_RUN", "reason": "UPSTREAM_INTEGRITY_BLOCKED"}
        integrity_checks.setdefault("design_preservation", {"status": "NOT_RUN"})
        l2_status = "BLOCKED"
        l3_status = "BLOCKED"
        l3_metrics = {"blocked": True, "reasons": sorted(set(integrity_reasons))}
        track_angle_craft = {
            "policy": TRACK_ANGLE_CRAFT_POLICY["policy"],
            "hard_gate": False,
            "blocked": True,
            "reason": "INTEGRITY_BLOCKED",
            "threshold_deg": TRACK_ANGLE_CRAFT_POLICY["threshold_deg"],
            "total_violations": None,
            "by_severity": {"soft": None, "hard": None},
            "soft_deduction_points": None,
            "hard_deduction_points": None,
            "deduction_points": None,
            "score_100": None,
            "violations": [],
        }
    else:
        findings.extend(raw_drc_findings)
        # --- L2b: Parameterized Fab Capability Envelope (reported independently from Raw KiCad DRC!) ---
        l2_fab_ok = True
        if geom["tracks"] and min_tr_w < eff_min_track_mm - 1e-4:
            l2_fab_ok = False
            findings.append(AttributionFinding("L2_FAB", "L2_FAB_MIN_TRACK", "FAIL", "*", min_tr_w, eff_min_track_mm, "mm", f"Min track width {min_tr_w} mm below '{tier_cfg['tier']}' fab tier capability {eff_min_track_mm} mm."))
        if geom["vias"]:
            min_drill = min(v["drill_mm"] for v in geom["vias"])
            if min_drill < eff_min_drill_mm - 1e-4:
                l2_fab_ok = False
                findings.append(AttributionFinding("L2_FAB", "L2_FAB_MIN_DRILL", "FAIL", "*", min_drill, eff_min_drill_mm, "mm", f"Min via drill {min_drill} mm below '{tier_cfg['tier']}' fab tier capability {eff_min_drill_mm} mm."))
        l2_extra_findings = (
            _check_l2_fab_annular_ring(geom, eff_min_ar_mm)
            + _check_l2_fab_drill_to_copper(geom, eff_min_dtc_mm)
            + _check_l2_fab_solder_mask_sliver(geom, eff_min_mask_mm)
        )
        if l2_extra_findings:
            l2_fab_ok = False
            findings.extend(l2_extra_findings)

        # v0.4: <135° bends are a Craft metric, never an S1 hard gate.
        track_angle_craft = evaluate_track_angle_craft(
            geom, high_speed_nets=hs_angle_nets, differential_nets=diff_angle_nets, min_interior_angle_deg=135.0
        )
        if track_angle_craft["by_severity"]["soft"]:
            worst_soft = next(v for v in track_angle_craft["violations"] if v["severity"] == "soft")
            findings.append(AttributionFinding(
                "CRAFT", "CRAFT_TRACK_ANGLE_SOFT", "WARN", worst_soft["net"],
                worst_soft["angle_deg"], 135.0, "deg",
                f"Craft only: {track_angle_craft['by_severity']['soft']} ordinary-net bend(s) <135° "
                f"(public deduction {track_angle_craft['soft_deduction_points']} pts; hard_gate=false); excluded from hard gates.",
                location_mm=worst_soft["location_mm"],
            ))
        if track_angle_craft["by_severity"]["hard"]:
            worst_hard = next(v for v in track_angle_craft["violations"] if v["severity"] == "hard")
            findings.append(AttributionFinding(
                "CRAFT", "CRAFT_TRACK_ANGLE_HARD", "WARN", worst_hard["net"],
                worst_hard["angle_deg"], 135.0, "deg",
                f"Craft hard severity: {track_angle_craft['by_severity']['hard']} high-speed/differential bend(s) <135° "
                f"(public deduction {track_angle_craft['hard_deduction_points']} pts; hard_gate=false); excluded from S1 hard gates.",
                location_mm=worst_hard["location_mm"],
            ))

        l2_status = "PASS" if (kicad_raw_ok and l2_fab_ok) else "FAIL"
        # --- L3: Electrical Physics Proxy Checks ---
        l3_status, l3_findings, l3_metrics = _evaluate_layer3_electrical(geom, electrical_spec)
        findings.extend(l3_findings)

    # --- L4: Hardware Spot-Check Interface ---
    l4_interface = {
        "status": "NOT_EXECUTED_IN_V0_SIM_ONLY",
        "fab_gerber_eligible": (l1_status == "PASS" and l2_status == "PASS"),
        "protocol_version": "hw-spotcheck-v0.2",
        "required_bench_tests": [
            {"test_id": "HW1_CONTINUITY_SHORT", "method": "Flying-probe or DMM continuity & net-to-net isolation > 1 MOhm", "result": None},
            {"test_id": "HW2_THERMAL_LOAD", "method": "Apply rated DC current for 10 min; IR camera max ΔT <= spec", "result": None},
            {"test_id": "HW3_SIGNAL_INTEGRITY", "method": "TDR Z0 sweep & oscilloscope edge overshoot/ringing check", "result": None},
        ],
        "operator_signoff": None,
    }

    hard_gates_passed = (not integrity_blocked) and (l1_status == "PASS" and kicad_raw_ok and l2_fab_ok)
    electrical_passed: bool | None = (
        None if integrity_blocked or l3_status == "BLOCKED"
        else (True if l3_status == "PASS" else (False if l3_status == "FAIL" else None))
    )

    if integrity_blocked:
        joint_passed: bool | None = None  # BLOCKED is not a capability verdict
    elif not hard_gates_passed or electrical_passed is False:
        joint_passed = False
    elif electrical_passed is True:
        joint_passed = True
    else:
        joint_passed = None

    # EFDP: Electrical Failure after hard geometry/DRC gates pass
    efdp_case = bool((not integrity_blocked) and hard_gates_passed and electrical_passed is False)
    integrity_status = "BLOCKED" if integrity_blocked else "PASS"
    hard_gates_status = "BLOCKED" if integrity_blocked else ("PASS" if hard_gates_passed else "FAIL")
    if integrity_blocked:
        integrity_checks["overall"] = "BLOCKED"
        integrity_checks["reasons"] = sorted(set(integrity_reasons))
    s2_status = "BLOCKED" if integrity_blocked else (
        "PASS" if l3_status == "PASS" else ("FAIL" if l3_status == "FAIL" else "BLOCKED")
    )
    v04_report = {
        "schema": "nutpcb.s1_board_summary/1", "mode": "S1_BOARD_EVALUATION",
        "judge_version": JUDGE_V04_VERSION, "task": task_id, "scenario": task_version,
        "qualification": "APPROXIMATE", "use": "S1_LEGACY_UNCHANGED",
        "integrity": integrity_status, "hard_gates": hard_gates_status,
        "original_l3": l3_status, "s2_status": s2_status,
        "blocked": integrity_blocked,
        "blocked_reasons": sorted(set(integrity_reasons)),
        "counts": {
            "PASS": 1 if s2_status == "PASS" else 0,
            "FAIL": 1 if s2_status == "FAIL" else 0,
            "BLOCKED": 1 if s2_status == "BLOCKED" else 0,
            "EVALUATOR_ERROR": 0,
        },
        "continuous_metrics": {
            "drc": drc_continuous_metrics(drc, reference_pad_count),
            **(l3_metrics if isinstance(l3_metrics, dict) else {}),
            "routing": routing_metrics,
        },
    }

    return {
        "bench_version": BENCH_VERSION,
        "schema_version": SCHEMA_VERSION_V04,
        "judge_version": JUDGE_V04_VERSION,
        "kicad_version": KICAD_VERSION_PIN,
        "verification_status": VERIFICATION_STATUS,
        "task_id": task_id,
        "task_version": task_version,
        "board_path": _rel_path(pcb_path),
        "integrity": integrity_status,
        "integrity_details": integrity_checks,
        "hard_gates_status": hard_gates_status,
        "blocked": integrity_blocked,
        "blocked_reasons": sorted(set(integrity_reasons)),
        "report": v04_report,
        "board_stats": {
            "copper_layers": geom["copper_layers"],
            "width_mm": geom["width_mm"],
            "height_mm": geom["height_mm"],
            "area_cm2": geom["area_cm2"],
            "footprint_count": geom["footprint_count"],
            "pad_count": geom["pad_count"],
            "routable_net_count": geom["routable_net_count"],
            "track_count": geom["track_count"],
            "via_count": geom["via_count"],
            "zone_count": geom["zone_count"],
        },
        "drc_summary": {
            "kicad_version": drc.get("kicad_version"),
            "ok": drc.get("ok"),
            "error_count": drc.get("error_count"),
            "warning_count": drc.get("warning_count"),
            "unconnected_count": drc.get("unconnected_count"),
            "schematic_parity_checked": bool(drc.get("schematic_parity_checked", False)),
            "schematic_parity_error_count": drc.get("schematic_parity_error_count") if drc.get("schematic_parity_checked") else None,
            "schematic_parity_warning_count": drc.get("schematic_parity_warning_count") if drc.get("schematic_parity_checked") else None,
            "canonical_hash": drc.get("canonical_hash"),
            "elapsed_s": drc.get("elapsed_s"),
        },
        "fab_tier": fab_tier_meta,
        "cost_frozen_bom": cost_est,
        "gates": {
            "kicad_raw_drc_passed": kicad_raw_ok,
            "l1_integrity_passed": (l1_status == "PASS"),
            "l2_fab_rules_passed": (None if integrity_blocked else l2_fab_ok),
            "l3_electrical_proxy": l3_status,
            "l4_hardware_spot_check": l4_interface["status"],
        },
        "layers": {
            "L1_integrity": l1_status,
            "L2_factory_drc": l2_status,
            "L3_electrical_proxy": l3_status,
            "L4_hardware_spot_check": l4_interface["status"],
        },
        "l3_metrics": l3_metrics,
        "routing_metrics": routing_metrics,
        "continuous_metrics": {
            "drc": drc_continuous_metrics(drc, reference_pad_count),
            **(l3_metrics if isinstance(l3_metrics, dict) else {}),
            "routing": routing_metrics,
        },
        "track_angle_craft": track_angle_craft,
        "craft": {"track_angle": track_angle_craft},
        "l4_spot_check_interface": l4_interface,
        "kicad_raw_drc_passed": kicad_raw_ok,
        "drc_passed": hard_gates_passed,  # Combined L1+L2 hard gate
        "electrical_passed": electrical_passed,
        "joint_passed": joint_passed,
        "efdp_case": efdp_case,
        "findings": [asdict(f) for f in findings],
    }


def aggregate_meta_metrics(verdicts: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute Main Leaderboard Joint Pass Rate (with interval) & Independent Meta-Audit EFDP."""
    n = len(verdicts)
    if n == 0:
        return {"n": 0}
    raw_results = [v.get("kicad_raw_drc_passed", v["drc_passed"]) for v in verdicts
                   if v.get("hard_gates_status") != "BLOCKED" and not v.get("blocked")]
    raw_decided = [value for value in raw_results if type(value) is bool]
    raw_drc_pass = raw_decided.count(True)
    drc_pass = [v for v in verdicts if v["drc_passed"]]
    joint_true = sum(1 for v in verdicts if v["joint_passed"] is True)
    joint_indet = sum(1 for v in verdicts if v["joint_passed"] is None)
    joint_false = sum(1 for v in verdicts if v["joint_passed"] is False)

    drc_pass_decidable = [v for v in drc_pass if v["electrical_passed"] is not None]
    efdp_failures = sum(1 for v in drc_pass if v["efdp_case"])
    efdp_indet = len(drc_pass) - len(drc_pass_decidable)

    return {
        "n_tasks": n,
        "kicad_raw_drc_pass_count": raw_drc_pass,
        "kicad_raw_drc_decided_n": len(raw_decided),
        "kicad_raw_drc_pass_rate": round(raw_drc_pass / len(raw_decided), 4) if raw_decided else None,
        "hard_gate_pass_count": len(drc_pass),
        "drc_pass_count": len(drc_pass),
        "drc_pass_rate": round(len(drc_pass) / n, 4),
        "joint_pass_definite": joint_true,
        "joint_indeterminate": joint_indet,
        "joint_fail_definite": joint_false,
        "joint_pass_rate_interval": [round(joint_true / n, 4), round((joint_true + joint_indet) / n, 4)],
        "meta_audit_efdp": {
            "role": "INDEPENDENT_META_BENCHMARK_AUDIT_LAYER_NOT_LEADERBOARD_SCORE",
            "drc_passed_n": len(drc_pass),
            "efdp_failures_n": efdp_failures,
            "efdp_indeterminate_n": efdp_indet,
            "efdp_rate_interval": (
                [round(efdp_failures / len(drc_pass), 4), round((efdp_failures + efdp_indet) / len(drc_pass), 4)]
                if drc_pass
                else None
            ),
        },
    }
