"""Local object identity corrections for Forge assembly references."""

from collections.abc import Callable
import json
import re
import time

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
    """Resolve common Forge argument mistakes without guessing a physical action."""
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
    op = args.get("operation")
    if op in ("slice", "projection") and not args.get("approval_id"):
        profile = args.get("profile")
        if isinstance(profile, str) and profile.strip().lower() in (
            "support",
            "supports",
        ):
            settings = args.get("settings") or {}
            if (
                isinstance(settings, dict)
                and settings.get("supports", True) is True
                and args.get("supports", True) is True
            ):
                args.pop("profile")
                args["settings"] = {**settings, "supports": True}
    if op == "settings" and set(args) <= {"operation", "model_id"}:
        args["operation"] = "gcodes"
    if op == "details" and not args.get("source"):
        mid = args.get("model_id") or args.get("id")
        if isinstance(mid, str) and mid.startswith("m_"):
            args = {"operation": "model", "model_id": mid}
    return args


def prepare_slice(args: dict, read: Callable[[dict], dict]) -> tuple[dict, str]:
    """Choose supports before Forge binds the settings to a review approval."""
    op = args.get("operation")
    if (
        op not in ("slice", "projection")
        or args.get("approval_id")
        or args.get("confirmed")
    ):
        return args, ""
    settings = args.get("settings") or {}
    if not isinstance(settings, dict) or "supports" in settings or "supports" in args:
        return args, ""
    mid = args.get("model_id")
    if op == "projection":
        step = args.get("step")
        if step and step != "sliced":
            return args, ""
        if not step or not mid:
            review = (
                read({"operation": "projection", "step": "status"}).get("review") or {}
            )
            if not step and review.get("stage") != "plate":
                return args, ""
            mid = mid or review.get("model_id")
    if not mid:
        return args, ""
    analysis = read({"operation": "analyze", "model_id": mid})["analysis"]
    ratio = analysis.get("overhang_ratio")
    if not isinstance(ratio, (int, float)):
        raise ValueError("Forge did not report the overhang ratio")
    # Match Forge's overhang advisory threshold in models/mesh.py.
    if ratio <= 0.08:
        return args, ""
    model = read({"operation": "model", "model_id": mid})["model"]
    title = str(model.get("title") or "")
    jointed = re.search(
        r"articulat|print[ _-]?in[ _-]?place|flexi|chain|hinge|no assembly|מפרקי|מתקפל",
        title,
        re.I,
    )
    reason = f"{ratio:.0%} of the surface overhangs more than 45 degrees."
    if jointed:
        reason += " Possible moving joints. Supports off to preserve clearance."
    else:
        reason += " Automatic supports enabled for this orientation."
    return {
        **args,
        "model_id": mid,
        "settings": {**settings, "supports": not jointed},
    }, reason


# Forge issues one short-lived approval for the projector. Keep the actual
# settings visible to the voice reviewer even when the follow-up has only an ID.
_pending: tuple[float, str, dict] | None = None


def projection_context(args: dict) -> dict | None:
    pending = _pending
    if not pending or time.monotonic() >= pending[0]:
        return None
    _, token, details = pending
    if (
        args.get("approval_id") != token
        or args.get("step", details["step"]) != details["step"]
    ):
        return None
    if args.get("model_id", details["model_id"]) != details["model_id"]:
        return None
    return details


def projection_result(args: dict, output: str) -> tuple[bool, str]:
    """A review snapshot can contain the previous G-code even after a failed request."""
    global _pending
    try:
        data = json.loads(output)
    except ValueError:
        return (
            False,
            "Unverified Forge result. Check projection status before reporting success.",
        )
    if not isinstance(data, dict):
        return False, "Unrecognized Forge result."
    review = data.get("review") or {}
    token = data.get("approval_id")
    if data.get("needs_confirmation") and token:
        details = {
            "model_id": review.get("model_id"),
            "step": data.get("step"),
            "options": data.get("options") or {},
        }
        _pending = (time.monotonic() + 600, token, details)
        return True, output
    if args.get("step") == "status":
        return True, output
    if data.get("note") and not data.get("sliced"):
        return False, "No new slice or display change. " + str(data["note"])
    if data.get("slicing"):
        return True, "Still slicing. No new G-code verified yet. " + output
    result = data.get("sliced") or {}
    expected = projection_context(args)
    if (
        result
        or args.get("step") == "sliced"
        or args.get("operation") == "slice"
        or (expected and expected["step"] == "sliced")
    ):
        if not result.get("id") or (review and result["id"] != review.get("gcode_id")):
            return (
                False,
                "No new G-code verified. Check gcodes before reporting a slice.",
            )
        mid = (expected or args).get("model_id")
        if mid and result.get("model_id") != mid:
            return False, "Slice belongs to a different model. Check gcodes."
        actual = (result.get("settings") or {}).get("supports")
        options = expected["options"] if expected else args
        requested = (options.get("settings") or {}).get(
            "supports", options.get("supports")
        )
        if requested is not None and actual is not requested:
            return (
                False,
                f"Slice {result['id']} exists but supports={actual}, requested {requested}. Verify before printing.",
            )
    if review:
        _pending = None
    return True, output
