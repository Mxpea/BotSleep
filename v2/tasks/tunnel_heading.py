"""Persistent mining heading and terrain evidence for a model-authorized change."""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from typing import Any, Optional
from uuid import uuid4

from v2.bt.blackboard import Blackboard
from v2.domain import Coord3, HAZARD_BLOCKS, LIQUID_BLOCKS, NON_SOLID_BLOCKS, block_coord
from v2.gateway.world_proxy import VirtualWorldGateway

DIRECTIONS = ((1, 0), (0, 1), (-1, 0), (0, -1))
NAMES = ("east", "south", "west", "north")
MAX_BYPASS = 2


def course(bb: Blackboard, gw: VirtualWorldGateway) -> dict:
    """Load the per-dimension course, including galleries saved by earlier versions."""
    key = "mining_heading:" + bb.dimension
    state = bb.get(key)
    if state is None:
        saved = gw.db.load_checkpoint(key) if gw.db is not None else None
        if not isinstance(saved, dict) or saved.get("heading") not in range(4):
            # Import a gallery created before headings had a dedicated checkpoint.
            trails = bb.get("mine_trail_state")
            if not trails and gw.db is not None:
                trails = gw.db.load_checkpoint("mine_trail")
            trail = trails.get(bb.dimension) if isinstance(trails, dict) else None
            old = trail.get("tunnel_course") if isinstance(trail, dict) else None
            saved = {"heading": old.get("heading") if isinstance(old, dict) else None}
            if saved["heading"] in range(4) and gw.db is not None:
                gw.db.save_checkpoint(key, saved)
        state = dict(saved) if saved.get("heading") in range(4) else {}
        bb.set(key, state, writer="mining")
    return state


def _save(bb: Blackboard, gw: VirtualWorldGateway, state: dict) -> None:
    key = "mining_heading:" + bb.dimension
    if state != course(bb, gw):
        if gw.db is not None:
            gw.db.save_checkpoint(key, state)
        bb.set(key, state, writer="mining")


def switch_heading(bb: Blackboard, gw: VirtualWorldGateway, heading: int) -> None:
    """Persist a pivoted cardinal mining heading and clear any stale lateral bypass."""
    _save(bb, gw, {"heading": int(heading) % 4})


def note_step(bb: Blackboard, gw: VirtualWorldGateway, forward: int, chosen: int, x: int, z: int) -> None:
    """Commit the initial heading or account for a small lateral bypass."""
    state = course(bb, gw)
    heading = state.get("heading", forward)
    new = {"heading": heading}
    plane, lateral = (x, z) if heading % 2 == 0 else (z, x)
    bypass = state.get("bypass")
    if chosen != heading:
        if not bypass or list(bypass[:2]) != [plane, chosen]:
            bypass = [plane, chosen, lateral]
        new["bypass"] = bypass
    elif bypass and bypass[0] == plane:
        new["bypass"] = bypass
    _save(bb, gw, new)


def face_blocker(bb: Blackboard, gw: VirtualWorldGateway, origin: Coord3, index: int, rise: int = 0) -> Optional[str]:
    """Inspect one whole cut before using it as evidence for a detour or a turn."""
    dim = bb.dimension
    x, y, z = origin
    dx, dz = DIRECTIONS[index]
    nx, nz, ny = x + dx, z + dz, y + rise
    floor = (nx, ny - 1, nz)
    crown = (nx, max(ny, y) + 1, nz)
    cuts = [(nx, h, nz) for h in range(ny, crown[1] + 1)]
    if rise > 0:
        cuts.append((x, y + 2, z))
    cells = gw.prefetch_blocks(dim, [floor, *cuts], max_age=0.5)
    if any(not cells.get(c) or cells[c].name in {"unknown", "occluded", "void_air"} for c in (floor, *cuts)):
        return "unknown"
    if cells[floor].name in NON_SOLID_BLOCKS | HAZARD_BLOCKS:
        return "unsafe_floor"
    for c in cuts:
        name = cells[c].name
        if name in HAZARD_BLOCKS | LIQUID_BLOCKS or name in {"bedrock", "obsidian", "crafting_table", "furnace", "chest"}:
            return name
        if name == "cave_air":
            return "cave_opening"
    neighbors = {(cx + dx, cy, cz + dz) for cx, cy, cz in cuts
                 for dx, dz in DIRECTIONS} - set(cuts)
    exposed = gw.prefetch_blocks(dim, neighbors, max_age=0.5)
    if any(not exposed.get(c) or exposed[c].name in {"unknown", "void_air"} for c in neighbors):
        return "unknown"
    if any(exposed[c].name in LIQUID_BLOCKS | HAZARD_BLOCKS for c in neighbors):
        return "adjacent_fluid_or_hazard"
    if any(exposed[c].name == "cave_air" for c in neighbors):
        return "cave_opening"
    roofs = [crown, (x, y + 2, z)] if rise > 0 else [crown]
    for c in roofs:
        hazard = gw.mining_roof_hazard(dim, c, standing=origin, entities=bb.entities)
        if hazard:
            return "unknown" if hazard in {"unknown_roof", "unverified_falling_column"} else hazard
    return None


def directions(bb: Blackboard, gw: VirtualWorldGateway, origin: Coord3, heading: int, rise: int = 0,
               *, unknown: Optional[set] = None) -> Iterator[int]:
    """Offer a short side cut only if it can demonstrably rejoin the original heading."""
    x, y, z = origin
    state = course(bb, gw)
    plane, lateral = (x, z) if heading % 2 == 0 else (z, x)
    bypass = state.get("bypass")
    sides = [(heading + 1) % 4, (heading - 1) % 4]
    remaining = MAX_BYPASS
    if bypass and len(bypass) == 3 and bypass[0] == plane:
        sides = [bypass[1]]
        remaining -= abs(lateral - bypass[2])
    yield heading
    for side in sides:
        dx, dz = DIRECTIONS[side]
        for step in range(max(0, remaining)):
            at = (x + step * dx, y + step * rise, z + step * dz)
            blocked = face_blocker(bb, gw, at, side, rise)
            if blocked == "unknown" and unknown is not None:
                unknown.add(at)
            if blocked:
                break
            after = (at[0] + dx, at[1] + rise, at[2] + dz)
            rejoin = face_blocker(bb, gw, after, heading, rise)
            if rejoin == "unknown" and unknown is not None:
                unknown.add(after)
            if rejoin is None:
                yield side
                break


def _evidence(bb: Blackboard, gw: VirtualWorldGateway, heading: int, rises: Sequence[int]) -> Optional[dict]:
    pos = block_coord(bb.pos)
    reasons = []
    for rise in rises:
        reason = face_blocker(bb, gw, pos, heading, rise)
        if reason is None or reason == "unknown":
            return None
        unknown = set()
        if len(list(directions(bb, gw, pos, heading, rise, unknown=unknown))) > 1 or unknown:
            return None
        reasons.append(reason)
    candidates = [NAMES[i] for i in range(4) if i != heading and
                  any(face_blocker(bb, gw, pos, i, rise) is None for rise in rises)]
    return {"blocked_by": reasons, "candidates": candidates} if candidates else None


def request_review(bb: Blackboard, gw: VirtualWorldGateway, rises: Sequence[int]) -> bool:
    """Ask the planner only when the current heading and its bypasses are exhausted."""
    state = course(bb, gw)
    heading = state.get("heading")
    if heading is None:
        return False
    denied = bb.get("mining_heading_declined")
    if denied and denied[:3] == (bb.dimension, block_coord(bb.pos), heading) and denied[3] > time.monotonic():
        return False
    evidence = _evidence(bb, gw, heading, rises)
    if not evidence:
        return False
    request = dict(evidence, id=uuid4().hex, pos=list(block_coord(bb.pos)), dimension=bb.dimension,
                   goal=bb.active_goal_name, heading=NAMES[heading], rises=list(rises))
    bb.set("mining_heading_review", request, writer="mining")
    bb.last_failure_reason = "mine:heading_review"
    bb.log_event("mining", "heading_blocked", str(request))
    return True


def keep_heading(bb: Blackboard) -> None:
    """Retain the current heading and debounce a repeat request at this position."""
    request = bb.get("mining_heading_review")
    bb.set("mining_heading_declined", (bb.dimension, block_coord(bb.pos), NAMES.index(request["heading"]),
                                       time.monotonic() + 60.0), writer="planner")
    bb.set("mining_heading_review", None, writer="planner")


def apply_review(bb: Blackboard, gw: VirtualWorldGateway, args: dict[str, Any]) -> dict:
    """Accept a matching explicit model choice after rechecking local terrain."""
    request = bb.get("mining_heading_review")
    if (not request or bb.get("pending_frozen") or request["id"] != args.get("request_id")
            or request["dimension"] != bb.dimension or request["pos"] != list(block_coord(bb.pos))
            or request["goal"] != bb.active_goal_name):
        return {"ok": False, "error": "stale_heading_review"}
    direction = args.get("direction")
    if direction == "keep":
        keep_heading(bb)
        return {"ok": True, "action": "keep_heading"}
    old = course(bb, gw).get("heading")
    if old is None or NAMES[old] != request["heading"] or direction not in request["candidates"]:
        return {"ok": False, "error": "invalid_heading"}
    gw.invalidate_unknown_radius(bb.dimension, block_coord(bb.pos), radius=4)
    evidence = _evidence(bb, gw, old, request["rises"])
    if not evidence or direction not in evidence["candidates"]:
        bb.set("mining_heading_review", None, writer="planner")
        return {"ok": False, "error": "terrain_changed"}
    _save(bb, gw, {"heading": NAMES.index(direction)})
    bb.set("mining_heading_review", None, writer="planner")
    bb.log_event("mining", "heading_confirmed", f"{request['heading']} -> {direction} at {request['pos']}")
    return {"ok": True, "action": "heading_confirmed", "heading": direction}
