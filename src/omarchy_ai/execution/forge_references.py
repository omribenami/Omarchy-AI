"""Local object identity corrections for Forge assembly references."""

import json
import re

from ..config import CONFIG_DIR

FILE = CONFIG_DIR / "forge-references.json"


def identities() -> dict:
    try:
        return json.loads(FILE.read_text())
    except FileNotFoundError:
        return {}


def guidance(context: str) -> str:
    notes = [
        "For library m_ IDs use operation model with model_id. For one model on the projector "
        "use show with target projector and model_id. Only add a second model for an explicitly "
        "requested assembly. A missing Playground API requires a server update, not a fit task. "
        "Report pending display requests as pending until confirmed. For requested STL delivery via "
        "Flux, use send_to_phone with the exported path. A local export or chat attachment does "
        "not confirm delivery. If blocked, report the block and follow the confirmation instructions."
    ]
    for mid, item in identities().items():
        notes.append(
            f"{item['role']} = {mid} ({item['evidence']}). Rejected references: {', '.join(item['rejected'])}."
        )
    # Titles are clues, never evidence that a device is present.
    accessories = [
        mid
        for mid, title in re.findall(r"\b(m_[a-z0-9]+) '([^']+)'", context)
        if re.search(
            r"\b(?:holder|mount|stand|bracket|dock|adapter|cradle|case|hanger|wallmount)\b",
            title.replace("_", " "),
            re.I,
        )
    ]
    if accessories:
        notes.append(
            "Possible accessories, verify before using as a device: "
            + ", ".join(accessories)
        )
    return "\n".join([*notes, context])


def conflict(args: dict) -> str:
    if args.get("operation") not in ("playground", "show"):
        return ""
    ids = args.get("model_ids")
    references = ids[1:] if isinstance(ids, list) else []
    scene = args.get("scene")
    if isinstance(scene, str):
        try:
            scene = json.loads(scene)
        except ValueError:
            return "Scene unchanged. Supply a valid JSON scene."
    if isinstance(scene, dict) and isinstance(scene.get("refs"), list):
        references.extend(
            r.get("model_id") for r in scene["refs"] if isinstance(r, dict)
        )
    if not references:
        return ""
    requested = {str(i).strip().casefold() for i in references}
    for mid, item in identities().items():
        for rejected, title in item["rejected"].items():
            if requested.intersection((rejected.casefold(), title.casefold())):
                return (
                    f"Scene unchanged. {title} ({rejected}) was rejected as a reference. "
                    f"For {item['role']} use shape model with model_id {mid} "
                    f"({item['evidence']}). Read Playground before retrying."
                )
    return ""


def compare_pose(output: str) -> str:
    """Attach source assembly offsets to a scene read. Never apply them implicitly."""
    try:
        data = json.loads(output)
    except ValueError:
        return output
    if not isinstance(data, dict) or not isinstance(data.get("scene"), dict):
        return output
    scene = data["scene"]
    base = scene.get("model_transform") or {}
    if (
        any(base.get("position", []))
        or any(base.get("rotation", []))
        or base.get("scale", 1) != 1
    ):
        return output
    known = identities()
    comparisons = []
    for ref in scene.get("refs") or []:
        item = known.get(ref.get("model_id"), {})
        target = item.get("assemblies", {}).get(scene.get("model_id"))
        if not target or len(ref.get("position", [])) != 3:
            continue
        result = {"ref_id": ref["id"], "source_pose": target}
        if (
            ref.get("rotation", [0] * 3) == target["rotation"]
            and ref.get("scale", 1) == target["scale"]
        ):
            result["delta_mm_to_source"] = [
                round(a - b, 4) for a, b in zip(target["position"], ref["position"])
            ]
        comparisons.append(result)
    if not comparisons:
        return output
    return json.dumps({"assembly_comparison": comparisons, **data}, ensure_ascii=False)


def normalize(args: dict) -> dict:
    """Accept display aliases only for operations that address a screen."""
    args = dict(args)
    if "operation" not in args and args.get("action") in (
        "show",
        "playground",
        "viewer",
    ):
        args["operation"] = args.pop("action")
    if (
        args.get("operation") in ("show", "playground", "viewer")
        and "target" not in args
    ):
        display = args.get("display")
        if isinstance(display, str) and display.casefold() in (
            "projector",
            "tablet",
            "phone",
            "pc",
            "all",
        ):
            args["target"] = args.pop("display").casefold()
    return args
