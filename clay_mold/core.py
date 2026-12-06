"""Core domain rules for the layered clay-mold exercise.

The module is intentionally standard-library only.  A package is a JSON
document plus separately delivered original drawing files.  The rules here
encode the audit, alignment, material/tool, revision and scheduling checks
described by the exercise.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Serialization / fingerprints
# ---------------------------------------------------------------------------

def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def hash_canonical(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: str | Path) -> Dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def dump_json(path: str | Path, obj: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def drawing_summary(drawing: Dict[str, Any]) -> Dict[str, Any]:
    """The registered summary: named drawing, version, grid and block positions."""
    return {
        key: drawing.get(key)
        for key in ("drawing_id", "name", "author", "version", "grid", "blocks")
    }


def summary_fingerprint(drawing: Dict[str, Any]) -> str:
    return hash_canonical(drawing_summary(drawing))


# ---------------------------------------------------------------------------
# Geometry helpers.  Cell coordinates use a bottom-left origin: [x, y, w, h].
# ---------------------------------------------------------------------------

Rect = List[int]


def rect_cells(rect: Iterable[int]) -> set[Tuple[int, int]]:
    x, y, w, h = (int(v) for v in rect)
    return {(x + i, y + j) for i in range(w) for j in range(h)}


def transform_rect(rect: Iterable[int], transform: Optional[Iterable[int]]) -> Rect:
    dx, dy = list(transform or [0, 0])[:2]
    x, y, w, h = (int(v) for v in rect)
    return [x + int(dx), y + int(dy), w, h]


def find_by_id(items: Iterable[Dict[str, Any]], item_id: str) -> Optional[Dict[str, Any]]:
    for item in items or []:
        if item.get("id") == item_id or item.get("order_id") == item_id or item.get("build_id") == item_id:
            return item
    return None


def drawing_map(pkg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {d["drawing_id"]: d for d in pkg.get("drawings", [])}


def canonical_placement(pkg: Dict[str, Any], drawing_id: str) -> Tuple[List[int], Optional[str]]:
    """Return the transform used by the drawing's own finalized build."""
    for build in pkg.get("builds", []):
        for layer in build.get("layers", []):
            if layer.get("drawing_id") == drawing_id:
                return list(layer.get("transform", [0, 0])), build.get("build_id")
    return [0, 0], None


# ---------------------------------------------------------------------------
# Package / chain audit
# ---------------------------------------------------------------------------

def add_check(checks: List[Dict[str, Any]], code: str, severity: str, message: str,
              **details: Any) -> Dict[str, Any]:
    check = {"code": code, "severity": severity, "message": message, "details": details}
    checks.append(check)
    return check


def verify_chain(pkg: Dict[str, Any]) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []
    previous = "0" * 64
    for entry in pkg.get("chain", []):
        entry_prev = entry.get("prev_hash")
        if entry_prev != previous:
            add_check(checks, "CHAIN_LINK_BROKEN", "error",
                      f"模拟链第 {entry.get('seq')} 段前后指针不一致",
                      seq=entry.get("seq"), expected_prev=previous, actual_prev=entry_prev)
        payload = {
            "seq": entry.get("seq"),
            "kind": entry.get("kind"),
            "subject_id": entry.get("subject_id"),
            "digest": entry.get("digest"),
            "prev_hash": entry_prev,
        }
        expected_hash = hash_canonical(payload)
        if entry.get("hash") != expected_hash:
            add_check(checks, "CHAIN_HASH_MISMATCH", "error",
                      f"模拟链第 {entry.get('seq')} 段指纹不匹配",
                      seq=entry.get("seq"), expected=expected_hash, actual=entry.get("hash"))
        previous = entry.get("hash") or expected_hash
    if not pkg.get("chain"):
        add_check(checks, "CHAIN_EMPTY", "warning", "包内没有模拟链登记段")
    if not any(c["severity"] == "error" for c in checks):
        add_check(checks, "CHAIN_OK", "info", "模拟链指针与段指纹全部通过")
    return checks


def verify_package(pkg: Dict[str, Any], base_dir: str | Path) -> Dict[str, Any]:
    base_dir = Path(base_dir)
    checks = verify_chain(pkg)
    drawings_report: List[Dict[str, Any]] = []

    for drawing in pkg.get("drawings", []):
        did = drawing["drawing_id"]
        expected_summary = drawing.get("summary_digest")
        actual_summary = summary_fingerprint(drawing)
        summary_ok = expected_summary == actual_summary
        if not summary_ok:
            add_check(checks, "SUMMARY_FINGERPRINT_MISMATCH", "error",
                      f"图样 {did} 的摘要/块位置指纹不一致", drawing_id=did,
                      expected=expected_summary, actual=actual_summary)

        receipt = {
            "drawing_id": did,
            "name": drawing.get("name"),
            "version": drawing.get("version"),
            "summary_ok": summary_ok,
            "received": bool(drawing.get("received")),
            "original_ok": False,
        }
        if not drawing.get("received"):
            add_check(checks, "ORIGINAL_NOT_RECEIVED", "error",
                      f"独立/作者原图 {did} 尚未实收；只能阻断真正依赖它的构建",
                      drawing_id=did, original_path=drawing.get("original_path"))
            drawings_report.append(receipt)
            continue

        original_path = base_dir / drawing.get("original_path", "")
        if not original_path.is_file():
            add_check(checks, "ORIGINAL_FILE_MISSING", "error",
                      f"已登记实收的原图文件不存在：{drawing.get('original_path')}",
                      drawing_id=did, path=str(original_path))
        else:
            actual_file_hash = sha256_file(original_path)
            receipt["original_sha256"] = actual_file_hash
            if drawing.get("original_sha256") and actual_file_hash != drawing["original_sha256"]:
                add_check(checks, "ORIGINAL_DIGEST_MISMATCH", "error",
                          f"原图 {did} 的文件指纹与登记不符", drawing_id=did,
                          expected=drawing.get("original_sha256"), actual=actual_file_hash)
            else:
                receipt["original_ok"] = True
                add_check(checks, "ORIGINAL_OK", "info",
                          f"原图 {did} 已实收且文件指纹一致", drawing_id=did)
        drawings_report.append(receipt)

    for build in pkg.get("builds", []):
        datum_ids = {d.get("id") for d in pkg.get("datums", [])}
        if build.get("base_datum_id") not in datum_ids:
            add_check(checks, "DATUM_NOT_REGISTERED", "error",
                      f"构建 {build.get('build_id')} 的共同基准未登记",
                      build_id=build.get("build_id"), datum_id=build.get("base_datum_id"))
        for layer in build.get("layers", []):
            if layer.get("drawing_id") not in drawing_map(pkg):
                add_check(checks, "LAYER_DRAWING_MISSING", "error",
                          f"构建 {build.get('build_id')} 引用了不存在的图样",
                          build_id=build.get("build_id"), drawing_id=layer.get("drawing_id"))

    old_products = pkg.get("materials", {}).get("old_finished", [])
    locked_old = [o for o in old_products if o.get("locked_outer_edge") or not o.get("reworkable", True)]
    if locked_old:
        add_check(checks, "OLD_FINISHED_LOCKED", "info",
                  "旧成品保持锁定外缘且不得再切：" + ", ".join(o["id"] for o in locked_old),
                  old_product_ids=[o["id"] for o in locked_old])

    errors = [c for c in checks if c["severity"] == "error"]
    return {
        "package_id": pkg.get("package_id"),
        "title": pkg.get("title"),
        "fingerprints_ok": not any(c["code"] in {"CHAIN_HASH_MISMATCH", "CHAIN_LINK_BROKEN",
                                                 "SUMMARY_FINGERPRINT_MISMATCH",
                                                 "ORIGINAL_DIGEST_MISMATCH"} for c in checks),
        "complete": not errors,
        "checks": checks,
        "drawings": drawings_report,
        "blocked_drawing_ids": [d["drawing_id"] for d in drawings_report if not d["original_ok"]],
    }


def material_desk(pkg: Dict[str, Any], base_dir: str | Path) -> Dict[str, Any]:
    """Material-desk view: verified usable layers, common datum and remake regions."""
    base_dir = Path(base_dir)
    audit = verify_package(pkg, base_dir)
    receipt_by_id = {item["drawing_id"]: item for item in audit["drawings"]}
    drawings = drawing_map(pkg)

    usable_layers: List[Dict[str, Any]] = []
    for build in pkg.get("builds", []):
        for layer in build.get("layers", []):
            drawing_id = layer.get("drawing_id")
            drawing = drawings.get(drawing_id, {})
            receipt = receipt_by_id.get(drawing_id, {})
            usable = bool(drawing and receipt.get("summary_ok") and receipt.get("original_ok"))
            reasons = []
            if not drawing:
                reasons.append("图样未登记")
            if not receipt.get("summary_ok"):
                reasons.append("摘要/块位置指纹未过")
            if not receipt.get("original_ok"):
                reasons.append("原图未实收或文件指纹不符")
            usable_layers.append({
                "build_id": build.get("build_id"),
                "layer_id": layer.get("layer_id"),
                "role": layer.get("role"),
                "drawing_id": drawing_id,
                "drawing_name": drawing.get("name"),
                "version": drawing.get("version"),
                "author": drawing.get("author"),
                "transform": layer.get("transform", [0, 0]),
                "usable": usable,
                "blocking_reasons": reasons,
            })

    reworkable_regions: List[Dict[str, Any]] = []
    for build in pkg.get("builds", []):
        for drawing_id, block_ids in build.get("author_redo", {}).items():
            drawing = drawings.get(drawing_id, {})
            blocks = {b.get("id"): b for b in drawing.get("blocks", [])}
            for block_id in block_ids or []:
                block = blocks.get(block_id, {})
                reworkable_regions.append({
                    "source": "build_author_redo",
                    "build_id": build.get("build_id"),
                    "drawing_id": drawing_id,
                    "block_id": block_id,
                    "rect": block.get("rect"),
                    "note": "构建登记中作者准许重做的区域",
                })

    for revision in pkg.get("revisions", []):
        if revision.get("status") != "approved":
            continue
        target_block = find_by_id(drawings.get(revision.get("drawing_id"), {}).get("blocks", []),
                                  revision.get("target_block_id") or "")
        reworkable_regions.append({
            "source": "approved_revision",
            "revision_id": revision.get("revision_id"),
            "order_id": revision.get("order_id"),
            "build_id": revision.get("build_id"),
            "drawing_id": revision.get("drawing_id"),
            "block_id": revision.get("target_block_id"),
            "rect": (revision.get("updated_block") or {}).get("rect") or (target_block or {}).get("rect"),
            "old_pattern": revision.get("old_pattern"),
            "new_pattern": revision.get("new_pattern"),
            "note": revision.get("note"),
        })

    materials = pkg.get("materials", {})
    return {
        "package_id": pkg.get("package_id"),
        "common_datums": pkg.get("datums", []),
        "usable_layers": usable_layers,
        "reworkable_regions": reworkable_regions,
        "protected_old_finished": materials.get("old_finished", []),
        "whole_blank_slots": materials.get("whole_blank_slots", []),
        "audit": {
            "fingerprints_ok": audit["fingerprints_ok"],
            "complete": audit["complete"],
            "error_count": len([c for c in audit["checks"] if c["severity"] == "error"]),
        },
    }


# ---------------------------------------------------------------------------
# Geometry assembly and production evaluation
# ---------------------------------------------------------------------------

def build_layer_geometry(pkg: Dict[str, Any], layer: Dict[str, Any],
                         revisions: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    drawings = drawing_map(pkg)
    drawing = drawings.get(layer.get("drawing_id"), {})
    transform = layer.get("transform", [0, 0])
    revisions = revisions or []
    features: List[Dict[str, Any]] = []

    for block in drawing.get("blocks", []):
        rect = transform_rect(block.get("rect", [0, 0, 1, 1]), transform)
        feature = dict(block)
        feature.update({
            "rect": rect,
            "source_block_id": block.get("id"),
            "layer_id": layer.get("layer_id"),
            "drawing_id": drawing.get("drawing_id"),
            "transform": list(transform),
            "revised": False,
        })
        for revision in revisions:
            if (revision.get("drawing_id") == drawing.get("drawing_id")
                    and revision.get("target_block_id") == block.get("id")
                    and revision.get("status") == "approved"):
                feature["pattern"] = revision.get("new_pattern", feature.get("pattern"))
                feature["revised"] = True
                feature["revision_id"] = revision.get("revision_id")
                updated = revision.get("updated_block") or {}
                if isinstance(updated.get("rect"), list):
                    feature["rect"] = transform_rect(updated["rect"], transform)
        features.append(feature)

    return {
        "layer_id": layer.get("layer_id"),
        "drawing_id": drawing.get("drawing_id"),
        "drawing_name": drawing.get("name"),
        "version": drawing.get("version"),
        "author": drawing.get("author"),
        "role": layer.get("role"),
        "transform": list(transform),
        "thickness_mm": drawing.get("thickness_mm", layer.get("thickness_mm", 0)),
        "override": layer.get("override", False),
        "expected_drawing_id": (layer.get("override") or {}).get("expected_drawing_id")
        if isinstance(layer.get("override"), dict) else None,
        "features": features,
    }


def geometry_volume_mm3(geometry: Dict[str, Any], cell_mm: float) -> Tuple[float, List[Dict[str, Any]]]:
    layer_counts: List[Dict[str, Any]] = []
    total = 0.0
    for layer in geometry.get("layers", []):
        solid: set[Tuple[int, int]] = set()
        cut: set[Tuple[int, int]] = set()
        for feature in layer.get("features", []):
            cells = rect_cells(feature.get("rect", [0, 0, 0, 0]))
            if feature.get("type") == "notch" or feature.get("material") is False or feature.get("cutout"):
                cut.update(cells)
            else:
                solid.update(cells)
        occupied = solid - cut
        volume = len(occupied) * float(cell_mm) ** 2 * float(layer.get("thickness_mm") or 0)
        total += volume
        layer_counts.append({
            "layer_id": layer.get("layer_id"),
            "drawing_id": layer.get("drawing_id"),
            "occupied_cells": len(occupied),
            "thickness_mm": layer.get("thickness_mm"),
            "volume_mm3": round(volume, 3),
        })
    return round(total, 3), layer_counts


def _find_feature(geometry_layer: Dict[str, Any], feature_id: Optional[str],
                  feature_type: Optional[str] = None) -> Optional[Dict[str, Any]]:
    for feature in geometry_layer.get("features", []):
        if feature_id and feature.get("id") == feature_id:
            return feature
    if feature_type:
        for feature in geometry_layer.get("features", []):
            if feature.get("type") == feature_type:
                return feature
    return None


def evaluate_order(pkg: Dict[str, Any], order_id: str,
                   overrides: Optional[Dict[str, Any]] = None,
                   base_dir: str | Path | None = None,
                   used_slots: Optional[set[str]] = None) -> Dict[str, Any]:
    overrides = overrides or {}
    used_slots = used_slots or set()
    checks: List[Dict[str, Any]] = []
    order = find_by_id(pkg.get("orders", []), order_id)
    if order is None:
        raise KeyError(f"订单不存在: {order_id}")
    build = find_by_id(pkg.get("builds", []), order.get("build_id", ""))
    if build is None:
        add_check(checks, "BUILD_NOT_FOUND", "error", f"订单 {order_id} 没有定版构建")
        return {"order_id": order_id, "status": "blocked", "checks": checks}

    drawings = drawing_map(pkg)
    base_dir = Path(base_dir) if base_dir else Path.cwd()

    # Effective layers, allowing the tested "swap in another real surface".
    effective_layers: List[Dict[str, Any]] = []
    for layer in build.get("layers", []):
        effective = dict(layer)
        if overrides.get("surface_drawing_id") and layer.get("role") == "surface":
            actual_id = overrides["surface_drawing_id"]
            if actual_id != layer.get("drawing_id"):
                placement_transform, alternate_build = canonical_placement(pkg, actual_id)
                effective["drawing_id"] = actual_id
                effective["transform"] = placement_transform
                effective["override"] = {
                    "expected_drawing_id": layer.get("drawing_id"),
                    "alternate_build_id": alternate_build,
                }
        effective_layers.append(effective)

    revisions = [r for r in pkg.get("revisions", [])
                 if r.get("order_id") == order_id and r.get("status") == "approved"]
    geometry = {
        "grid": build.get("grid", {}),
        "base_datum_id": build.get("base_datum_id"),
        "layers": [build_layer_geometry(pkg, layer, revisions) for layer in effective_layers],
    }
    cell_mm = float(geometry["grid"].get("cell_mm", 10))
    volume, layer_counts = geometry_volume_mm3(geometry, cell_mm)

    # Drawing fingerprints / original receipts and registration-version checks.
    for layer in geometry["layers"]:
        drawing = drawings.get(layer["drawing_id"])
        if drawing is None:
            add_check(checks, "DRAWING_NOT_FOUND", "error",
                      f"层 {layer['layer_id']} 引用的图样不存在", drawing_id=layer["drawing_id"])
            continue

        if drawing.get("summary_digest") != summary_fingerprint(drawing):
            add_check(checks, "SUMMARY_FINGERPRINT_MISMATCH", "error",
                      f"图样 {drawing['drawing_id']} 摘要指纹不正确", drawing_id=drawing["drawing_id"])

        if not drawing.get("received"):
            add_check(checks, "ORIGINAL_NOT_RECEIVED", "error",
                      f"层 {layer['layer_id']} 依赖的原图 {drawing['drawing_id']} 未到",
                      drawing_id=drawing["drawing_id"], layer_id=layer["layer_id"])
        elif base_dir:
            original_path = base_dir / drawing.get("original_path", "")
            if not original_path.is_file():
                add_check(checks, "ORIGINAL_FILE_MISSING", "error",
                          f"原图文件缺失：{drawing.get('original_path')}", drawing_id=drawing["drawing_id"])
            elif drawing.get("original_sha256") and sha256_file(original_path) != drawing["original_sha256"]:
                add_check(checks, "ORIGINAL_DIGEST_MISMATCH", "error",
                          f"原图 {drawing['drawing_id']} 文件指纹不符", drawing_id=drawing["drawing_id"])

        build_grid = build.get("grid", {})
        drawing_grid = drawing.get("grid", {})
        if drawing_grid.get("cell_mm") and float(drawing_grid["cell_mm"]) != float(build_grid.get("cell_mm", cell_mm)):
            add_check(checks, "GRID_CELL_MISMATCH", "error",
                      f"图样 {drawing['drawing_id']} 格距与构建基准不一致",
                      drawing_cell_mm=drawing_grid.get("cell_mm"), build_cell_mm=build_grid.get("cell_mm"))

        if layer.get("override"):
            expected_id = layer["expected_drawing_id"]
            alternate_build = layer["override"].get("alternate_build_id")
            add_check(
                checks,
                "SURFACE_VERSION_NOT_REGISTERED_FOR_BUILD",
                "error",
                f"替换面层 {drawing.get('name')}@{drawing.get('version')} 虽来源真实且可过摘要，"
                f"但不属于 {build['build_id']} 的定版登记；法定面层应为 {expected_id}",
                expected_drawing_id=expected_id,
                actual_drawing_id=layer["drawing_id"],
                actual_name=drawing.get("name"),
                actual_version=drawing.get("version"),
                alternate_build_id=alternate_build,
            )

        # Every transformed block must remain on the common physical grid.
        cols = int(build.get("grid", {}).get("cols", 0))
        rows = int(build.get("grid", {}).get("rows", 0))
        for feature in layer.get("features", []):
            xs = [c[0] for c in rect_cells(feature["rect"])]
            ys = [c[1] for c in rect_cells(feature["rect"])]
            if xs and (min(xs) < 0 or max(xs) >= cols or min(ys) < 0 or max(ys) >= rows):
                add_check(checks, "LAYER_OUTSIDE_COMMON_GRID", "error",
                          f"特征 {feature.get('id')} 变换后越出共同格网",
                          feature_id=feature.get("id"), rect=feature["rect"], grid=[cols, rows])

    # Alignment requirements: the core ordinary-order gate.
    alignment_results: List[Dict[str, Any]] = []
    layers_by_id = {layer["layer_id"]: layer for layer in geometry["layers"]}
    for requirement in order.get("alignment", []):
        surface_layer = layers_by_id.get(requirement.get("surface_layer"), {})
        reference_layer = layers_by_id.get(requirement.get("reference_layer"), {})
        surface_feature = _find_feature(surface_layer, requirement.get("surface_feature"),
                                        requirement.get("surface_type", "notch"))
        reference_feature = _find_feature(reference_layer, requirement.get("reference_feature"),
                                          requirement.get("reference_type", "flange"))
        expected_rect = requirement.get("expected_rect")
        if expected_rect is None and reference_feature:
            expected_rect = reference_feature.get("rect")
        actual_rect = surface_feature.get("rect") if surface_feature else None
        expected_cells = rect_cells(expected_rect) if expected_rect else set()
        actual_cells = rect_cells(actual_rect) if actual_rect else set()
        ok = bool(surface_feature and reference_feature and expected_cells == actual_cells)
        result = {
            "id": requirement.get("id"),
            "ok": ok,
            "surface_layer": requirement.get("surface_layer"),
            "surface_feature": surface_feature.get("id") if surface_feature else requirement.get("surface_feature"),
            "reference_layer": requirement.get("reference_layer"),
            "reference_feature": reference_feature.get("id") if reference_feature else requirement.get("reference_feature"),
            "expected_rect": expected_rect,
            "actual_rect": actual_rect,
            "expected_cells": sorted(expected_cells),
            "actual_cells": sorted(actual_cells),
        }
        alignment_results.append(result)
        if ok:
            add_check(checks, "FEATURE_ALIGNMENT_OK", "info",
                      f"{result['surface_feature']} 已对准 {result['reference_feature']}："
                      f"格子 {sorted(expected_cells)}", **result)
        else:
            add_check(checks, "FEATURE_ALIGNMENT_MISMATCH", "error",
                      f"面层缺口 {result['surface_feature']} 未对准凸缘 "
                      f"{result['reference_feature']}；期望 {expected_rect}，实际 {actual_rect}",
                      **result)

    # Locked outer boundary and overlap / author permissions.
    for layer in geometry["layers"]:
        for feature in layer.get("features", []):
            if feature.get("locked_outer"):
                add_check(checks, "LOCKED_OUTER_EDGE_PRESERVED", "info",
                          f"锁定外缘 {feature.get('id')} 保留在同一物理基准",
                          feature_id=feature.get("id"), rect=feature.get("rect"))

    materials = pkg.get("materials", {})
    for overlap in build.get("overlaps", []):
        if not overlap.get("authorized"):
            add_check(checks, "OVERLAP_NOT_AUTHORIZED", "error",
                      f"叠接区域 {overlap.get('id')} 未获作者准许", overlap_id=overlap.get("id"))
            continue
        for layer_id in overlap.get("layers", []):
            layer = layers_by_id.get(layer_id)
            if not layer:
                continue
            drawing = drawings.get(layer.get("drawing_id"), {})
            authors = overlap.get("authors") or []
            if authors and drawing.get("author") not in authors:
                add_check(checks, "OVERLAP_AUTHOR_NOT_AUTHORIZED", "error",
                          f"图样作者 {drawing.get('author')} 不在叠接授权名单 {authors} 中",
                          overlap_id=overlap.get("id"), layer_id=layer_id,
                          drawing_id=drawing.get("drawing_id"))
        add_check(checks, "OVERLAP_AUTHORIZED", "info",
                  f"叠接区域 {overlap.get('id')} 已按登记授权处理",
                  overlap_id=overlap.get("id"), region_rect=overlap.get("region_rect"))

    # Clay batch.
    clay_id = overrides.get("clay_batch_id") or order.get("clay_batch_id")
    clay = find_by_id(materials.get("clay_batches", []), clay_id or "")
    if clay is None:
        add_check(checks, "CLAY_BATCH_NOT_FOUND", "error", f"坯料批次不存在：{clay_id}", clay_batch_id=clay_id)
    else:
        if not clay.get("usable", True):
            add_check(checks, "CLAY_BATCH_UNUSABLE", "error", f"坯料 {clay_id} 已标记不可用")
        if float(clay.get("thickness_mm", 0)) < float(order.get("required_blank_thickness_mm", 0)):
            add_check(checks, "CLAY_THICKNESS_BELOW_REQUIRED", "error",
                      f"坯料厚度 {clay.get('thickness_mm')}mm 达不到约定 "
                      f"{order.get('required_blank_thickness_mm')}mm", clay_batch_id=clay_id)
        if float(clay.get("available_volume_mm3", 0)) < volume:
            add_check(checks, "CLAY_VOLUME_INSUFFICIENT", "error",
                      f"坯料体积不足：需要 {volume}mm³，可用 {clay.get('available_volume_mm3')}mm³",
                      required_mm3=volume, available_mm3=clay.get("available_volume_mm3"))
        else:
            add_check(checks, "CLAY_MATERIAL_READY", "info",
                      f"坯料 {clay_id} 齐备，估算耗料 {volume:.1f}mm³（{volume / 1000:.2f}cm³）",
                      clay_batch_id=clay_id, usage_mm3=volume)

    # Mold head / tool thickness.  A thin head is the canonical "materials are
    # present but the assembly cannot be formed" failure.
    head_id = overrides.get("mold_head_id") or order.get("mold_head_id")
    head = find_by_id(materials.get("mold_heads", []), head_id or "")
    required_thickness = float(order.get("required_blank_thickness_mm", 0))
    if head is None:
        add_check(checks, "MOLD_HEAD_NOT_FOUND", "error", f"模头不存在：{head_id}", mold_head_id=head_id)
    else:
        if not head.get("available", True):
            add_check(checks, "MOLD_HEAD_UNAVAILABLE", "error", f"模头 {head_id} 当前不可用")
        rated = float(head.get("rated_blank_thickness_mm", 0))
        if rated < required_thickness:
            add_check(checks, "MOLD_HEAD_THICKNESS_BELOW_REQUIRED", "error",
                      f"模头 {head_id} 额定坯厚 {rated:g}mm，低于约定坯厚 "
                      f"{required_thickness:g}mm；材料仍齐但模头装不成/压不出",
                      mold_head_id=head_id, rated_blank_thickness_mm=rated,
                      required_blank_thickness_mm=required_thickness)
        else:
            add_check(checks, "MOLD_HEAD_READY", "info",
                      f"模头 {head_id} 额定坯厚 {rated:g}mm，满足约定 {required_thickness:g}mm",
                      mold_head_id=head_id)

    station_id = order.get("station_id")
    station = find_by_id(materials.get("stations", []), station_id or "")
    if station_id and station is None:
        add_check(checks, "STATION_NOT_FOUND", "warning", f"加工工位未登记：{station_id}", station_id=station_id)

    slot_info: Optional[Dict[str, Any]] = None
    slot_id = order.get("whole_blank_slot_id")
    if slot_id:
        slot = find_by_id(materials.get("whole_blank_slots", []), slot_id)
        if slot is None:
            add_check(checks, "WHOLE_SLOT_NOT_FOUND", "error", f"整坯时段不存在：{slot_id}")
        elif slot_id in used_slots or slot.get("used_by"):
            occupant = order_id if slot_id in used_slots else slot.get("used_by")
            add_check(checks, "WHOLE_SLOT_ALREADY_USED", "error",
                      f"唯一整坯时段 {slot_id} 已被 {occupant} 使用", slot_id=slot_id, used_by=occupant)
            slot_info = dict(slot)
        else:
            slot_info = {"id": slot_id, "available": True, "reserved_for": order_id}
            add_check(checks, "WHOLE_SLOT_AVAILABLE", "info",
                      f"整坯时段 {slot_id} 可留给 {order_id} 一次定形", slot_id=slot_id)

    # Revision / incremental rework analysis.
    rework_tasks: List[Dict[str, Any]] = []
    changed_block_ids: List[str] = []
    layer_by_drawing = {layer.get("drawing_id"): layer.get("layer_id") for layer in build.get("layers", [])}
    for revision in revisions:
        target_id = revision.get("target_block_id")
        drawing_id = revision.get("drawing_id")
        drawing = drawings.get(drawing_id, {})
        target_block = find_by_id(drawing.get("blocks", []), target_id or "") if target_id else None
        target_rect = (revision.get("updated_block") or {}).get("rect") or (target_block or {}).get("rect")
        cells = len(rect_cells(target_rect)) if target_rect else 0
        layer_id = layer_by_drawing.get(drawing_id)
        layer_geom = layers_by_id.get(layer_id, {})
        thickness = float(layer_geom.get("thickness_mm") or 0)
        rework_volume = cells * cell_mm ** 2 * thickness
        task = {
            "revision_id": revision.get("revision_id"),
            "order_id": order_id,
            "drawing_id": drawing_id,
            "layer_id": layer_id,
            "block_id": target_id,
            "scope": revision.get("rework_scope", "block_only"),
            "change_type": revision.get("change_type"),
            "old_pattern": revision.get("old_pattern"),
            "new_pattern": revision.get("new_pattern"),
            "approved_by": revision.get("author"),
            "rework_cells": cells,
            "rework_clay_mm3": round(rework_volume, 3),
            "action": "只重加工修订指向的局部块；独立嵌片保留更换能力",
        }
        rework_tasks.append(task)
        if target_id:
            changed_block_ids.append(target_id)
        add_check(checks, "REVISION_REWORK_BLOCK", "warning",
                  f"修订 {revision.get('revision_id')} 要求重新加工块 {target_id}："
                  f"{revision.get('old_pattern')} → {revision.get('new_pattern')}", **task)
        allowed_redo = build.get("author_redo", {}).get(revision.get("drawing_id"), [])
        if allowed_redo and target_id not in allowed_redo and not revision.get("rework_authorization"):
            add_check(checks, "REDO_SCOPE_NOT_AUTHORIZED", "error",
                      f"修订目标 {target_id} 不在构建 {build.get('build_id')} 登记的作者准许重做范围 {allowed_redo} 内")
        else:
            add_check(checks, "REDO_SCOPE_CONFIRMED", "info",
                      f"重加工块 {target_id} 属于构建登记准许范围或已有作者最新批准")

    all_block_ids = [b.get("id") for d in pkg.get("drawings", [])
                     if d.get("drawing_id") in {l.get("drawing_id") for l in build.get("layers", [])}
                     for b in d.get("blocks", [])]
    reusable_block_ids = sorted(set(all_block_ids) - set(changed_block_ids))

    errors = [c for c in checks if c["severity"] == "error"]
    return {
        "order_id": order_id,
        "customer": order.get("customer"),
        "build_id": build.get("build_id"),
        "build_name": build.get("name"),
        "status": "ready" if not errors else "blocked",
        "checks": checks,
        "geometry": geometry,
        "alignment": alignment_results,
        "layer_material": layer_counts,
        "material_usage_mm3": volume,
        "material_usage_cm3": round(volume / 1000.0, 3),
        "clay_batch": clay,
        "mold_head": head,
        "slot": slot_info,
        "rework": {
            "tasks": rework_tasks,
            "changed_block_ids": sorted(set(changed_block_ids)),
            "reusable_block_ids": reusable_block_ids,
            "incremental_clay_mm3": round(sum(t["rework_clay_mm3"] for t in rework_tasks), 3),
        },
        "overrides": overrides,
    }


# ---------------------------------------------------------------------------
# Offcut reclaim / wash-room ledger
# ---------------------------------------------------------------------------
#
# 约定：
#   * 用途约束以“来源图样登记”为准，不看袋自己的标称（两袋泥看着一样）。
#   * 回料只核来源相容/清洗程度/可烧容量，不因来源原图未到而阻断——未到的原图
#     阻断的是“新制”，不是“已裁下的坯边回收”。
#   * 只有一个清洗器：清洗程度是逐袋闸门；两种工艺对清洗的要求不同。

def offcut_from_order(pkg: Dict[str, Any], order_id: str,
                      base_dir: str | Path | None = None) -> Dict[str, Any]:
    """实际坯余：从一张订单的实跑几何里，只取真正被裁掉的格子（缺口/非料/掏空）。

    这些格子就是凸缘落点处裁下的坯边。产品本体另行列出，绝不回炉。
    """
    result = evaluate_order(pkg, order_id, base_dir=base_dir)
    grid = result.get("geometry", {}).get("grid", {})
    cols, rows = int(grid.get("cols", 0)), int(grid.get("rows", 0))
    cell_mm = float(grid.get("cell_mm", 10))
    offcuts: List[Dict[str, Any]] = []
    for layer in result.get("geometry", {}).get("layers", []):
        cut: set[Tuple[int, int]] = set()
        for feature in layer.get("features", []):
            if (feature.get("type") == "notch" or feature.get("material") is False
                    or feature.get("cutout")):
                cut |= rect_cells(feature.get("rect", [0, 0, 0, 0]))
        cut = {(x, y) for (x, y) in cut if 0 <= x < cols and 0 <= y < rows}
        if not cut:
            continue
        thickness = float(layer.get("thickness_mm") or 0)
        volume = len(cut) * cell_mm ** 2 * thickness
        offcuts.append({
            "order_id": order_id,
            "drawing_id": layer.get("drawing_id"),
            "layer_id": layer.get("layer_id"),
            "cells": sorted(cut),
            "thickness_mm": thickness,
            "volume_mm3": round(volume, 3),
        })
    return {
        "order_id": order_id,
        "status": result.get("status"),
        "drawing_ids": sorted({o["drawing_id"] for o in offcuts}),
        "offcut_mm3": round(sum(o["volume_mm3"] for o in offcuts), 3),
        "product_usage_mm3": result.get("material_usage_mm3"),
        "offcuts": offcuts,
    }


def _scope_of(pkg: Dict[str, Any], bag: Dict[str, Any]) -> Optional[str]:
    """来源图样登记用途优先；袋自报只能在没有登记时兜底。"""
    reclaim = pkg.get("materials", {}).get("reclaim", {})
    registered = reclaim.get("source_drawings", {}).get(bag.get("from_drawing_id"), {})
    return registered.get("usage_scope") or bag.get("usage_scope")


def _reclaim_bag(pkg: Dict[str, Any], bag: Dict[str, Any],
                 approved_bucket: Dict[str, Any], process: str) -> Dict[str, Any]:
    """回料房独立核一袋来源相容、清洗程度和可烧容量。"""
    reclaim = pkg.get("materials", {}).get("reclaim", {})
    source_drawings = reclaim.get("source_drawings", {})
    wash_levels = reclaim.get("wash_levels", {})
    kiln = reclaim.get("kiln", {})
    drawings = drawing_map(pkg)
    capacity = float(kiln.get("batch_capacity_mm3", 0))

    drawing_id = bag.get("from_drawing_id")
    registered = source_drawings.get(drawing_id)
    scope = _scope_of(pkg, bag)
    drawing = drawings.get(drawing_id, {})

    compat_reasons: List[str] = []
    if not drawing_id:
        compat_reasons.append("没有可追溯的来处图样")
    elif registered is None:
        compat_reasons.append(f"来源图样 {drawing_id} 未在回料房登记用途")
    elif scope not in {"general", "replica_only"}:
        compat_reasons.append(f"{drawing_id} 用途约束未知（{scope}）")
    compat_ok = not compat_reasons
    source_unreceived = bool(drawing_id and drawing and not drawing.get("received"))

    wash_state = bag.get("wash_state")
    wash = wash_levels.get(wash_state)
    # 两种回料工艺对清洗的要求：
    #  * wash_reclaim_blend：未清洗先入待处置位，复洗、小批验证后才投桶；
    #  * kiln_intake_offset：开炉时核实际各袋并与用料一起冲减，只需“已除杂可用”，
    #    unwashed 的“仅粗除杂未清洗”仍不足以进炉，故清洗闸门照旧——清洗器只有一台。
    needs_wash = wash_state != "cleaned"
    wash_ok = not needs_wash

    volume = float(bag.get("volume_mm3", 0))
    capacity_ok = 0 < volume <= capacity
    must_keep = bool(compat_ok and wash_ok and capacity_ok)

    reasons: List[str] = []
    if not compat_ok:
        reasons.extend(compat_reasons)
    if not wash_ok:
        reasons.append(f"清洗程度不足：{wash or wash_state}（需复洗后才能回用）")
    if not capacity_ok:
        reasons.append(f"可烧容量不足：本袋 {volume:g}mm³，炉容 {capacity:g}mm³"
                       if volume > capacity else "本袋无有效体积")

    continue_supply = bool(scope == "replica_only" and approved_bucket
                           and approved_bucket.get("usage_scope") == "replica_only"
                           and approved_bucket.get("approved"))
    if not must_keep:
        bucket_route = None
    elif continue_supply:
        bucket_route = approved_bucket.get("bucket_id")
    elif scope == "general":
        bucket_route = f"{kiln.get('id', 'KILN')}-GENERAL-BATCH"
    else:
        bucket_route = None
    return {
        "bag_id": bag.get("bag_id"),
        "from_drawing_id": drawing_id,
        "usage_scope": scope,
        "source_ok": compat_ok,
        "source_note": ("仅限复制品料（不得混通用泥）" if scope == "replica_only"
                        else "可与通用泥混回" if scope == "general"
                        else "; ".join(compat_reasons)),
        "source_unreceived": source_unreceived,
        "wash_state": wash_state,
        "wash_ok": wash_ok,
        "needs_wash": needs_wash,
        "capacity_ok": capacity_ok,
        "volume_mm3": volume,
        "must_keep": must_keep,
        "continue_supply_to": approved_bucket.get("bucket_id") if continue_supply else None,
        "bucket_route": bucket_route,
        "hold_reasons": reasons,
    }


def _apply_reclaim_overrides(pkg: Dict[str, Any],
                             overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把一次对照改动应用到包副本。

    支持三种改动：
      * drawing_id -> {usage_scope} 改来源图样登记用途（“换源图用途”真正的做法）；
      * bag_id -> {usage_scope|wash_state|from_drawing_id} 只改该袋自身属性；
      * {"*": {...}} 对全部袋/纯料桶生效（例如把清洗器整体关掉）。
    """
    overrides = overrides or {}
    if not overrides:
        return pkg
    work = copy.deepcopy(pkg)
    reclaim = work.setdefault("materials", {}).setdefault("reclaim", {})
    for key, change in overrides.items():
        if key != "*" and key in reclaim.get("source_drawings", {}):
            reclaim["source_drawings"][key].update(
                {k: v for k, v in change.items() if k == "usage_scope"})
    global_over = overrides.get("*") or {}
    for section in ("bags", "late_arrivals"):
        for item in reclaim.get(section, []):
            change = dict(global_over)
            change.update(overrides.get(item.get("bag_id"), {}))
            item.update({k: v for k, v in change.items()
                         if k in ("from_drawing_id", "usage_scope", "wash_state", "volume_mm3")})
    if isinstance(reclaim.get("approved_pure_bucket"), dict):
        reclaim["approved_pure_bucket"].update(
            {k: v for k, v in (overrides.get(reclaim["approved_pure_bucket"].get("bucket_id"), {}))
             .items() if k in ("volume_mm3", "usage_scope")})
    return work


def _run_reclaim_on(pkg: Dict[str, Any], process: str) -> Dict[str, Any]:
    reclaim = pkg.get("materials", {}).get("reclaim", {})
    kiln = reclaim.get("kiln", {})
    bucket = reclaim.get("approved_pure_bucket", {})
    washer_ready = any(w.get("available") for w in kiln.get("washers", []))
    bags = [_reclaim_bag(pkg, raw, bucket, process)
            for raw in (list(reclaim.get("bags", [])) + list(reclaim.get("late_arrivals", [])))]

    buckets = [b for b in bags if b["must_keep"]]
    held = [b for b in bags if not b["must_keep"]]
    capacity = float(kiln.get("batch_capacity_mm3", 0))
    general_volume = sum(b["volume_mm3"] for b in buckets if b["usage_scope"] == "general")
    pure_volume = sum(b["volume_mm3"] for b in buckets if b["usage_scope"] == "replica_only")
    general_ok = general_volume <= capacity if general_volume else True
    # 纯料桶续供预算 = 桶起始量 + 进桶袋（桶须续供，先到先得）。
    pure_cap = float(bucket.get("volume_mm3", 0))
    pure_ok = pure_volume <= pure_cap if pure_volume else True
    if not general_ok:
        held.extend(b for b in buckets if b["usage_scope"] == "general")
        buckets = [b for b in buckets if b["usage_scope"] != "general"]
        general_volume = 0.0
    if not pure_ok:
        held.extend(b for b in buckets if b["usage_scope"] == "replica_only")
        buckets = [b for b in buckets if b["usage_scope"] != "replica_only"]
        pure_volume = 0.0

    if held and any(b["needs_wash"] for b in held):
        washer_note = "待处置袋含未清洗料；仅一台清洗器，须逐袋复洗后才能再投桶"
    elif not washer_ready:
        washer_note = "清洗器不可用：任何回收都要等待"
    elif process == "kiln_intake_offset":
        washer_note = "开炉冲减：已清洗袋与现有用料一并核销；未清洗袋仍须复洗"
    else:
        washer_note = "清洗器可用；本次仅已清洗袋可入桶，原袋存放待小批验证"
    produced = bool(buckets)
    return {
        "process": process,
        "kiln": kiln.get("id"),
        "washer_ready": washer_ready,
        "washer_note": washer_note,
        "bags": bags,
        "bucket_verdicts": buckets,
        "held_verdicts": held,
        "blended_bucket": {
            "produced": produced,
            "general_volume_mm3": round(general_volume, 3),
            "pure_volume_mm3": round(pure_volume, 3),
            "within_kiln_capacity": general_ok,
            "within_pure_bucket": pure_ok,
            "next_kiln_volume_mm3": round(general_volume, 3),
        },
        "approved_pure_bucket": bucket,
        "reclaimable_mm3": round(general_volume + pure_volume, 3),
    }


def run_reclaim(pkg: Dict[str, Any], base_dir: str | Path | None = None,
                overrides: Optional[Dict[str, Any]] = None,
                process: str = "wash_reclaim_blend") -> Dict[str, Any]:
    """执行一次回料：逐袋核来源/清洗/容量，能烧的混成料桶供下一炉，其余入待处置位。

    overrides 只作用于本次评测的包副本，绝不改动原包。
    """
    if process not in {"wash_reclaim_blend", "kiln_intake_offset"}:
        raise ValueError("process must be 'wash_reclaim_blend' or 'kiln_intake_offset'")
    return _run_reclaim_on(_apply_reclaim_overrides(pkg, overrides), process)


def run_reclaim_scenarios(pkg: Dict[str, Any],
                          base_dir: str | Path | None = None) -> Dict[str, Any]:
    """题面要求的两次对照：换同一袋的来源用途；只改同一袋的清洗状态。

    每次都与基线对照，报告是否真的产出料桶以及实际可再领量。
    """
    base = run_reclaim(pkg, base_dir=base_dir)
    reclaim = pkg.get("materials", {}).get("reclaim", {})
    replica_bag = next((b["bag_id"] for b in reclaim.get("bags", [])
                        if _scope_of(pkg, b) == "replica_only"), "BAG-STANDALONE-01")
    replica_drawing = next((b["from_drawing_id"] for b in reclaim.get("bags", [])
                            if _scope_of(pkg, b) == "replica_only"), "D-STANDALONE-01")
    safe_bag = next((b["bag_id"] for b in reclaim.get("bags", [])
                     if _scope_of(pkg, b) == "general" and b.get("wash_state") == "cleaned"),
                    "BAG-TOPNOTCH-LEGAL")

    # 场景一：换源图用途——把独立图样的登记用途改成 general。
    scope_swap = run_reclaim(pkg, base_dir=base_dir,
                             overrides={replica_drawing: {"usage_scope": "general"}})
    # 场景二：只改同一袋的清洗状态——合规通用袋改成未清洗。
    wash_swap = run_reclaim(pkg, base_dir=base_dir,
                            overrides={safe_bag: {"wash_state": "unwashed"}})

    def _summary(result: Dict[str, Any]) -> Dict[str, Any]:
        vb = result["blended_bucket"]
        return {
            "produced": vb["produced"],
            "next_kiln_volume_mm3": vb["next_kiln_volume_mm3"],
            "reclaimable_mm3": result["reclaimable_mm3"],
            "bucket_bags": [b["bag_id"] for b in result["bucket_verdicts"]],
            "held_bags": [b["bag_id"] for b in result["held_verdicts"]],
        }

    return {
        "base": _summary(base), "scope_swap": _summary(scope_swap),
        "wash_swap": _summary(wash_swap),
        "scope_change": {"drawing_id": replica_drawing, "bag_id": replica_bag,
                         "usage_scope": "replica_only -> general"},
        "wash_change": {"bag_id": safe_bag, "wash_state": "cleaned -> unwashed"},
        "scope_produced": scope_swap["blended_bucket"]["produced"],
        "wash_produced": wash_swap["blended_bucket"]["produced"],
        "scope_reclaimable_mm3": scope_swap["reclaimable_mm3"],
        "wash_reclaimable_mm3": wash_swap["reclaimable_mm3"],
    }


def run_reclaim_process_choice(pkg: Dict[str, Any],
                               base_dir: str | Path | None = None) -> Dict[str, Any]:
    """午前纯料桶必须续供、只有一个清洗器时的工艺判定。

    两法都能为正常来件补料：
      * wash_reclaim_blend：按明确来处原袋存放，清洗/小批验证后再投桶；
      * kiln_intake_offset：开炉时核实际各袋，与现有用料一起冲减。
    判定：哪袋必须留、迟来改版后的已有一桶能否再领。
    """
    strict = run_reclaim(pkg, base_dir=base_dir, process="wash_reclaim_blend")
    offset = run_reclaim(pkg, base_dir=base_dir, process="kiln_intake_offset")
    bucket = strict.get("approved_pure_bucket", {})
    replica_clean = [b for b in strict["bags"] if b["usage_scope"] == "replica_only"
                     and b["source_ok"] and not b["needs_wash"]]
    late = [b for b in strict["bags"] if b.get("bag_id", "").startswith("BAG-LATE")]

    bucket_supply_ok = bool(bucket.get("must_continue_supply")) and bool(replica_clean)
    late_from_general = bool(late and late[0]["usage_scope"] == "general")
    # 迟来改版袋：已有一桶 = 其来源（通用）已有的回料桶；若该袋已清洗则可再领。
    late_reclaim_ok = bool(late and late[0]["must_keep"] and late_from_general)
    if not late:
        late_status = "无迟来袋"
    elif late_reclaim_ok:
        late_status = "迟来袋已清洗、通用桶在，可再领"
    else:
        late_status = "迟来袋未清洗（仅粗除杂），桶不能领，先入待处置位复洗"

    # 哪袋须留：用途受限的复制品袋留在专用路线；未清洗袋留待处置位等唯一清洗器。
    usage_restricted_bags = [b["bag_id"] for b in strict["bags"]
                             if b["usage_scope"] == "replica_only" and b["source_ok"]]
    wash_pending_bags = [b["bag_id"] for b in strict["bags"] if b["needs_wash"]]
    must_hold = [b["bag_id"] for b in strict["bags"]
                 if b["bag_id"] in usage_restricted_bags or b["bag_id"] in wash_pending_bags]
    return {
        "chosen_process": "wash_reclaim_blend",
        "reason": "按明确来处原袋存放，待小批验证后再投桶；开炉冲减作对照。",
        "approved_bucket": bucket,
        "bucket_must_continue": bucket_supply_ok,
        "bucket_suppliers": [b["bag_id"] for b in replica_clean],
        "usage_restricted_bags": usage_restricted_bags,
        "wash_pending_bags": wash_pending_bags,
        "must_hold_bags": must_hold,
        "must_hold_reasons": {b["bag_id"]: (b["hold_reasons"] or [b["source_note"]])
                              for b in strict["bags"] if b["bag_id"] in must_hold},
        "washers": [w.get("id") for w in pkg.get("materials", {}).get("reclaim", {})
                    .get("kiln", {}).get("washers", []) if w.get("available")],
        "wash_only_one_note": "仅一台清洗器：未清洗袋须排队复洗，不能与进桶动作同时进行。",
        "late_bag": late[0]["bag_id"] if late else None,
        "late_status": late_status,
        "late_reclaimable": late_reclaim_ok,
        "late_bucket": f"{pkg.get('materials', {}).get('reclaim', {}).get('kiln', {}).get('id', 'KILN')}-GENERAL-BATCH" if late_reclaim_ok else None,
        "strict_reclaimable_mm3": strict["reclaimable_mm3"],
        "offset_reclaimable_mm3": offset["reclaimable_mm3"],
        "both_processes_supply": bool(strict["blended_bucket"]["produced"]
                                       and offset["blended_bucket"]["produced"]),
    }


def reclaim_worktree_handoff(pkg: Dict[str, Any], order_id: str = "ORD-NORMAL",
                             base_dir: str | Path | None = None) -> Dict[str, Any]:
    """制坯端经工房签收链 + 下刀格位，把实际坯余与回料袋对接。

    逐项报出：仍留在成品里的嵌块（不回炉）、本次能领回的余料、受用途约束的部分。
    """
    base_dir = Path(base_dir) if base_dir else ROOT / "examples"
    result = evaluate_order(pkg, order_id, base_dir=base_dir)
    receipts = {d["drawing_id"]: d for d in verify_package(pkg, base_dir)["drawings"]}
    offcut = offcut_from_order(pkg, order_id, base_dir=base_dir)
    reclaim = run_reclaim(pkg, base_dir=base_dir)

    product_blocks: List[Dict[str, Any]] = []
    for layer in result.get("geometry", {}).get("layers", []):
        for feature in layer.get("features", []):
            is_cut = (feature.get("type") == "notch" or feature.get("material") is False
                      or feature.get("cutout"))
            product_blocks.append({
                "layer_id": layer.get("layer_id"),
                "block_id": feature.get("id"),
                "type": feature.get("type"),
                "rect": feature.get("rect"),
                "retained_in_product": not is_cut,
            })

    reclaimable: List[Dict[str, Any]] = []
    usage_restricted: List[Dict[str, Any]] = []
    wash_blocked: List[Dict[str, Any]] = []
    for bag in reclaim["bags"]:
        signed = bag["from_drawing_id"] in offcut["drawing_ids"]
        receipt = receipts.get(bag["from_drawing_id"], {})
        entry = {
            "bag_id": bag["bag_id"],
            "from_drawing_id": bag["from_drawing_id"],
            "signature_receipt_ok": bool(receipt.get("original_ok")),
            "signature_receipt": receipt,
            "from_this_order": signed,
            "usage_scope": bag["usage_scope"],
            "volume_mm3": bag["volume_mm3"],
        }
        if bag["must_keep"] and bag["usage_scope"] == "general" and signed:
            reclaimable.append(entry)
        elif bag["usage_scope"] == "replica_only":
            usage_restricted.append({**entry, "restriction": "独立图样专供复制品，不能混通用泥"})
        else:
            wash_blocked.append({**entry,
                                 "restriction": "; ".join(bag["hold_reasons"]) or "本轮不可领回"})
    return {
        "order_id": order_id,
        "order_status": result.get("status"),
        "product_usage_mm3": offcut["product_usage_mm3"],
        "product_blocks": product_blocks,
        "actual_offcut_mm3": offcut["offcut_mm3"],
        "actual_offcut_cells": offcut["offcuts"],
        "reclaimable": reclaimable,
        "reclaimable_mm3": round(sum(x["volume_mm3"] for x in reclaimable), 3),
        "usage_restricted": usage_restricted,
        "usage_restricted_mm3": round(sum(x["volume_mm3"] for x in usage_restricted), 3),
        "wash_blocked": wash_blocked,
        "wash_blocked_mm3": round(sum(x["volume_mm3"] for x in wash_blocked), 3),
        "reclaim_ledger": reclaim,
    }


# ---------------------------------------------------------------------------
# Pre-kiln session choice
# ---------------------------------------------------------------------------

def run_session_plan(pkg: Dict[str, Any], plan: str,
                     base_dir: str | Path | None = None) -> Dict[str, Any]:
    """Execute one chosen工艺 in an isolated copy of the slot ledger."""
    if plan not in {"stacked_whole", "modular_inset"}:
        raise ValueError("plan must be 'stacked_whole' or 'modular_inset'")
    session_pkg = copy.deepcopy(pkg)
    base_dir = Path(base_dir) if base_dir else ROOT / "examples"

    if plan == "stacked_whole":
        chosen_order = "ORD-B"
        chosen = evaluate_order(session_pkg, chosen_order, base_dir=base_dir)
        revision_order = evaluate_order(session_pkg, "ORD-A", base_dir=base_dir)
        slot = find_by_id(session_pkg.get("materials", {}).get("whole_blank_slots", []), "SLOT-WHOLE-01")
        slot_after = None
        if chosen["status"] == "ready" and slot is not None:
            slot["used_by"] = chosen_order
            slot_after = dict(slot)
        return {
            "selected_plan": plan,
            "decision": "选择乙的同尺寸双层获准叠合，用唯一整坯时段一次定形；至少乙取得实际坯件。",
            "chosen_order": chosen_order,
            "chosen_result": chosen,
            "revision_analysis_order": "ORD-A",
            "revision_result": revision_order,
            "whole_slot_after": slot_after,
            "artifacts": {
                "ORD-B": "output/order-b-whole-blank.html",
                "ORD-A-diagnostic/revision": "output/order-a-revision-plan.html",
            },
        }

    chosen_order = "ORD-A"
    chosen = evaluate_order(session_pkg, chosen_order, base_dir=base_dir)
    b_preview = evaluate_order(session_pkg, "ORD-B", base_dir=base_dir)
    slot = find_by_id(session_pkg.get("materials", {}).get("whole_blank_slots", []), "SLOT-WHOLE-01")
    return {
        "selected_plan": plan,
        "decision": "选择甲的独立可复刻嵌片工艺：只重做批准修订的局部纹样块，交付保留更换能力的嵌层；不占用整坯时段。",
        "chosen_order": chosen_order,
        "chosen_result": chosen,
        "alternative_order": "ORD-B",
        "alternative_preview": b_preview,
        "whole_slot_after": dict(slot) if slot else None,
        "artifacts": {
            "ORD-A": "output/order-a-inset-replaceable.html",
            "ORD-B-not-run": "output/order-b-whole-blank.html",
        },
    }


# ---------------------------------------------------------------------------
# New-customer intake entry
# ---------------------------------------------------------------------------

def _intake_geometry(payload: Dict[str, Any]) -> Dict[str, Any]:
    grid = payload.get("grid", {"cols": 6, "rows": 6, "cell_mm": 10})
    layers: List[Dict[str, Any]] = []
    for index, raw_layer in enumerate(payload.get("layers", [])):
        features: List[Dict[str, Any]] = []
        if raw_layer.get("features"):
            for feature in raw_layer["features"]:
                item = dict(feature)
                item.setdefault("id", f"{raw_layer.get('layer_id', 'L')}-F{len(features) + 1}")
                features.append(item)
        else:
            rect = raw_layer.get("rect") or [0, 0, grid.get("cols", 6), grid.get("rows", 6)]
            features.append({
                "id": raw_layer.get("body_feature_id", f"{raw_layer.get('layer_id', 'L')}-BODY"),
                "type": "body",
                "rect": rect,
                "material": True,
                "locked_outer": bool(raw_layer.get("locked_outer", False)),
            })
        if raw_layer.get("notch_rect"):
            features.append({
                "id": raw_layer.get("notch_feature_id", f"{raw_layer.get('layer_id', 'L')}-NOTCH"),
                "type": "notch",
                "rect": raw_layer["notch_rect"],
                "material": False,
            })
        layers.append({
            "layer_id": raw_layer.get("layer_id", f"L{index + 1}"),
            "drawing_id": raw_layer.get("drawing_id", f"D-INTAKE-{index + 1}"),
            "drawing_name": raw_layer.get("name", raw_layer.get("layer_id", f"层{index + 1}")),
            "version": raw_layer.get("version", "intake"),
            "author": raw_layer.get("author", payload.get("customer", "新客户")),
            "role": raw_layer.get("role", "layer"),
            "transform": raw_layer.get("transform", [0, 0]),
            "thickness_mm": float(raw_layer.get("thickness_mm", 0) or 0),
            "features": features,
        })
    return {"grid": grid, "base_datum_id": payload.get("base_datum_id", "DATUM-INTAKE"), "layers": layers}


def validate_intake(payload: Dict[str, Any]) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    required = ["intake_id", "customer", "grid", "layers"]
    for key in required:
        if not payload.get(key):
            add_check(checks, "INTAKE_FIELD_MISSING", "error", f"办理入口缺少字段：{key}", field=key)

    grid = payload.get("grid") or {}
    try:
        cols = int(grid.get("cols", 0)); rows = int(grid.get("rows", 0)); cell_mm = float(grid.get("cell_mm", 0))
        if cols <= 0 or rows <= 0 or cell_mm <= 0:
            raise ValueError
        add_check(checks, "INTAKE_GRID_OK", "info", f"格网 {cols}×{rows}，格距 {cell_mm:g}mm")
    except (TypeError, ValueError):
        add_check(checks, "INTAKE_GRID_INVALID", "error", "网格列数、行数和格距必须为正数", grid=grid)
        cols, rows, cell_mm = 0, 0, 10.0

    layers = payload.get("layers") or []
    layer_ids = [l.get("layer_id") for l in layers]
    if len(layer_ids) != len(set(layer_ids)):
        add_check(checks, "INTAKE_LAYER_ID_DUPLICATE", "error", "层位置 ID 必须唯一", layer_ids=layer_ids)
    if not layers:
        add_check(checks, "INTAKE_LAYERS_EMPTY", "error", "至少录入一组层位置")

    geometry = _intake_geometry(payload)
    volume, layer_counts = geometry_volume_mm3(geometry, cell_mm) if cols and rows else (0.0, [])

    required_thickness = float(payload.get("required_blank_thickness_mm") or
                               sum(float(l.get("thickness_mm") or 0) for l in layers))
    tool = payload.get("tool") or payload.get("mold_head") or (payload.get("tools") or [{}])[0]
    if isinstance(tool, dict):
        rated = float(tool.get("rated_blank_thickness_mm") or tool.get("thickness_mm") or 0)
        if rated < required_thickness:
            add_check(checks, "INTAKE_TOOL_THICKNESS_INSUFFICIENT", "error",
                      f"录入模头额定坯厚 {rated:g}mm 低于约定 {required_thickness:g}mm",
                      tool_id=tool.get("id"), rated=rated, required=required_thickness)
        else:
            add_check(checks, "INTAKE_TOOL_OK", "info",
                      f"工具 {tool.get('id', '未命名')} 满足坯厚 {required_thickness:g}mm", tool=tool)
    else:
        add_check(checks, "INTAKE_TOOL_MISSING", "error", "必须录入可用模头/工具及其额定坯厚")

    material = payload.get("material") or payload.get("clay") or (payload.get("materials") or [{}])[0]
    available = float((material or {}).get("available_volume_mm3") or 0)
    if material and available < volume:
        add_check(checks, "INTAKE_MATERIAL_INSUFFICIENT", "error",
                  f"录入坯料体积不足：需要 {volume:.1f}mm³，可用 {available:.1f}mm³")
    elif material:
        add_check(checks, "INTAKE_MATERIAL_OK", "info",
                  f"坯料可覆盖估算耗料 {volume:.1f}mm³", material_id=material.get("id"))

    for alignment in payload.get("alignment", []):
        expected = alignment.get("expected_rect")
        actual = alignment.get("actual_rect")
        by_id = {l["layer_id"]: l for l in geometry["layers"]}
        if alignment.get("surface_layer"):
            sf = _find_feature(by_id.get(alignment["surface_layer"], {}),
                               alignment.get("surface_feature"),
                               alignment.get("surface_type", "notch"))
            if actual is None and sf:
                actual = sf.get("rect")
        if expected is None and alignment.get("reference_layer"):
            rf = _find_feature(by_id.get(alignment["reference_layer"], {}),
                               alignment.get("reference_feature"),
                               alignment.get("reference_type", "flange"))
            if rf:
                expected = rf.get("rect")
        ok = bool(expected and actual and rect_cells(expected) == rect_cells(actual))
        add_check(checks, "INTAKE_ALIGNMENT_OK" if ok else "INTAKE_ALIGNMENT_MISMATCH",
                  "info" if ok else "error",
                  "录入对齐要求通过" if ok else f"录入的层位置未对齐：期望 {expected}，实际 {actual}",
                  expected_rect=expected, actual_rect=actual)

    accepted = not any(c["severity"] == "error" for c in checks)
    receipt = {
        "receipt_id": f"RCV-{payload.get('intake_id', 'NEW')}",
        "intake_id": payload.get("intake_id"),
        "customer": payload.get("customer"),
        "accepted": accepted,
        "received_at": payload.get("submitted_at") or None,
        "checks": checks,
        "geometry": geometry,
        "layer_material": layer_counts,
        "material_usage_mm3": volume,
        "material_usage_cm3": round(volume / 1000.0, 3),
        "required_blank_thickness_mm": required_thickness,
        "tool": tool,
        "material": material,
        "reworkable_regions": payload.get("reworkable_regions", []),
        "entry_point": "clay_mold intake / web intake form",
    }
    return receipt
