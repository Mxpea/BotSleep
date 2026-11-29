"""Shared ownership of portable stations across goals and emergency recovery."""

from typing import Any, Dict, Optional

from v2.bt.blackboard import Blackboard
from v2.domain import Coord3

_PORTABLE_STATION_SLOT = "owned_portable_stations"


def load_owned_stations(bb: Blackboard, db: Any) -> Dict[str, Dict[str, Any]]:
    """Read owned_portable_stations from Blackboard, hydrating once from DB checkpoint if present."""
    raw = bb.get(_PORTABLE_STATION_SLOT)
    if raw is None and db is not None and hasattr(db, "load_checkpoint"):
        saved = db.load_checkpoint(_PORTABLE_STATION_SLOT)
        raw = saved if isinstance(saved, dict) else {}
        bb.set(_PORTABLE_STATION_SLOT, dict(raw), writer="portable_stations")
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for kind, rec in raw.items():
        if isinstance(rec, dict) and isinstance(rec.get("dim"), str):
            pos = rec.get("pos")
            if isinstance(pos, (list, tuple)) and len(pos) == 3:
                out[str(kind)] = {"dim": str(rec["dim"]), "pos": [int(pos[0]), int(pos[1]), int(pos[2])]}
                if rec.get("shelter"):
                    out[str(kind)]["shelter"] = True
                prior = rec.get("prior")
                if isinstance(prior, dict) and isinstance(prior.get("dim"), str) and isinstance(prior.get("pos"), (list, tuple)) and len(prior["pos"]) == 3:
                    out[str(kind)]["prior"] = {"dim": str(prior["dim"]), "pos": [int(prior["pos"][0]), int(prior["pos"][1]), int(prior["pos"][2])]}
    return out


def get_owned_station_pos(bb: Blackboard, db: Any, kind: str) -> Optional[Coord3]:
    stations = load_owned_stations(bb, db)
    rec = stations.get(kind)
    if not isinstance(rec, dict):
        return None
    if rec.get("shelter") and isinstance(rec.get("prior"), dict):
        rec = rec["prior"]
    if rec.get("dim") != bb.dimension:
        return None
    pos = rec.get("pos")
    if isinstance(pos, (list, tuple)) and len(pos) == 3:
        return (int(pos[0]), int(pos[1]), int(pos[2]))
    return None


def save_owned_station(bb: Blackboard, db: Any, kind: str, dim: str, pos: Coord3, *, writer: str, shelter: bool = False) -> None:
    stations = load_owned_stations(bb, db)
    prev = stations.get(kind)
    entry: Dict[str, Any] = {"dim": str(dim), "pos": list(pos)}
    if shelter:
        entry["shelter"] = True
        if isinstance(prev, dict):
            prior = prev.get("prior") if prev.get("shelter") else {"dim": prev["dim"], "pos": list(prev["pos"])}
            if isinstance(prior, dict):
                entry["prior"] = prior
    stations[kind] = entry
    bb.set(_PORTABLE_STATION_SLOT, stations, writer=writer)
    if db is not None and hasattr(db, "save_checkpoint"):
        db.save_checkpoint(_PORTABLE_STATION_SLOT, stations)


def clear_owned_station(bb: Blackboard, db: Any, kind: str, *, writer: str, shelter: bool = False) -> None:
    stations = load_owned_stations(bb, db)
    if kind not in stations:
        return
    prev = stations.get(kind)
    if shelter and isinstance(prev, dict) and prev.get("shelter") and isinstance(prev.get("prior"), dict):
        stations[kind] = prev["prior"]
    elif not shelter and isinstance(prev, dict) and prev.get("shelter") and isinstance(prev.get("prior"), dict):
        prev_copy = dict(prev)
        prev_copy.pop("prior", None)
        stations[kind] = prev_copy
    else:
        stations.pop(kind, None)
    bb.set(_PORTABLE_STATION_SLOT, stations, writer=writer)
    if db is not None and hasattr(db, "save_checkpoint"):
        db.save_checkpoint(_PORTABLE_STATION_SLOT, stations)
