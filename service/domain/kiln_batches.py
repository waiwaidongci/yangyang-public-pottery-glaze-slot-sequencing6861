"""Pack dry, same-temperature and same-glaze pieces into one decided kiln-run batch."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import feeds, operations


REQUIRED = ("run_id", "kiln", "known_at", "small_seconds", "large_seconds", "pieces")
SIZES = ("small", "large")
MAX_PIECES = 24


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS kiln_runs (
            run_id TEXT PRIMARY KEY, digest TEXT NOT NULL, kiln TEXT NOT NULL,
            version INTEGER NOT NULL REFERENCES feed_publications(version),
            known_at INTEGER NOT NULL, start_at INTEGER NOT NULL, end_at INTEGER NOT NULL,
            result TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS kiln_batches (
            piece TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES kiln_runs(run_id),
            temperature TEXT NOT NULL, finish TEXT NOT NULL, size TEXT NOT NULL,
            fire_seconds INTEGER NOT NULL
        )
    """)


def piece_spec(value):
    if not isinstance(value, dict):
        raise ValueError("Each candidate piece must be an object")
    feeds.fields(value, ("piece", "finish", "temperature", "ware_cm", "size"))
    size = value["size"]
    if size not in SIZES:
        raise ValueError("size must be small or large")
    return {"piece": feeds.token(value["piece"], "piece"),
            "finish": feeds.token(value["finish"], "finish").lower(),
            "temperature": feeds.token(value["temperature"], "temperature").lower(),
            "ware_cm": feeds.number(value["ware_cm"], "ware_cm", 5, 150),
            "size": size}


def query(data):
    feeds.fields(data, REQUIRED)
    small = feeds.number(data["small_seconds"], "small_seconds", 60, 86400)
    large = feeds.number(data["large_seconds"], "large_seconds", 60, 86400)
    if large < small:
        raise ValueError("large_seconds must cover at least the small batch duration")
    pieces = data["pieces"]
    if not isinstance(pieces, list) or not 1 <= len(pieces) <= MAX_PIECES:
        raise ValueError(f"pieces must be an array of 1-{MAX_PIECES} candidates")
    specs = [piece_spec(item) for item in pieces]
    if len({item["piece"] for item in specs}) != len(specs):
        raise ValueError("pieces must name distinct identifiers")
    return {"run_id": feeds.token(data["run_id"], "run_id"),
            "kiln": feeds.token(data["kiln"], "kiln"),
            "known_at": feeds.timestamp(data["known_at"], "known_at"),
            "small_seconds": small, "large_seconds": large, "pieces": specs}


def kiln_slot(rows, identity):
    for row in rows:
        if row["id"] == identity:
            if row["kind"] != "kiln":
                raise ValueError("Named slot is not a kiln run")
            return row
    raise ServiceError(404, "kiln_unknown", "No kiln run with this identifier in the live calendar")


def classify(spec, fact, kiln, committed):
    """Reason a candidate cannot join this run, or None when it is loadable."""
    if spec["piece"] in committed:
        return "already_committed"
    if fact is None or fact.state["kind"] != "piece":
        return "dryness_unconfirmed"
    if fact.state["status"] != "ready":
        return "not_dry_enough"
    if fact.state["ready_at"] > fact.recorded_at:
        return "completion_timestamp_in_future"
    if spec["finish"] not in kiln["finishes"]:
        return "finish_unsupported"
    if spec["ware_cm"] > kiln["max_dimension"]:
        return "ware_too_large"
    return None


def pack(eligible, seconds):
    """Form every feasible batch: pairs of same-temperature, same-glaze smalls, or one large."""
    batches = []
    smalls = {}
    for spec in eligible:
        if spec["size"] == "large":
            batches.append({"pieces": [spec["piece"]], "size": "large",
                            "temperature": spec["temperature"], "finish": spec["finish"],
                            "fire_seconds": seconds["large"]})
        else:
            key = (spec["temperature"], spec["finish"])
            smalls.setdefault(key, []).append(spec["piece"])
    for (temperature, finish), names in sorted(smalls.items()):
        names.sort()
        for offset in range(0, len(names), 2):
            batches.append({"pieces": names[offset:offset + 2], "size": "small",
                            "temperature": temperature, "finish": finish,
                            "fire_seconds": seconds["small"]})
    # Fire as many pieces as possible; break ties deterministically by piece order.
    batches.sort(key=lambda batch: (-len(batch["pieces"]), batch["pieces"]))
    return batches


def piece_handoffs(db, piece):
    """Live glaze-turnover handoffs naming this piece; arranging never modifies them."""
    rows = db.execute("""
        SELECT h.id, p.request FROM work_handoffs h JOIN business_plans p USING(plan_id)
        WHERE h.state IN ('review', 'approved') ORDER BY h.id
    """).fetchall()
    return [row["id"] for row in rows if json.loads(row["request"]).get("piece") == piece]


def disposition(spec, seconds, future, states, decided):
    """Where a missed piece goes next: the earliest suitable open run, or rescheduling."""
    for row in future:
        if row["id"] in decided:
            continue
        if spec["finish"] not in row["finishes"] or spec["ware_cm"] > row["max_dimension"]:
            continue
        if seconds[spec["size"]] > row["end_at"] - row["start_at"]:
            continue
        fact = states.get(row["id"])
        if fact and (fact.state["kind"] != "slot" or not fact.state["open"]):
            continue
        return {"kind": "next_firing", "kiln": row["id"],
                "start_at": row["start_at"], "end_at": row["end_at"]}
    return {"kind": "rescheduled"}


def arrange(db, data):
    request = query(data)
    digest = payload_hash(data)
    previous = db.execute("SELECT digest, result FROM kiln_runs WHERE run_id=?",
                          (request["run_id"],)).fetchone()
    if previous:
        if previous["digest"] != digest:
            raise ServiceError(409, "run_conflict", "Use a different identifier for a new kiln run arrangement")
        return json.loads(previous["result"])
    active = feeds.active(db)
    rows = feeds.rows(db, active["feed"])
    kiln = kiln_slot(rows, request["kiln"])
    if db.execute("SELECT 1 FROM kiln_runs WHERE kiln=?", (kiln["id"],)).fetchone():
        raise ServiceError(409, "kiln_already_arranged", "This kiln run already has a decided batch")
    if request["known_at"] > kiln["start_at"]:
        raise ValueError("Arrangement timestamp cannot follow the start of the kiln run")
    states = operations.snapshot(db, request["known_at"], kiln["start_at"])
    slot = states.get(kiln["id"])
    if slot and (slot.state["kind"] != "slot" or not slot.state["open"]):
        raise ServiceError(409, "kiln_unavailable", "Kiln run is closed by a live studio update")
    run_seconds = kiln["end_at"] - kiln["start_at"]
    seconds = {"small": request["small_seconds"], "large": request["large_seconds"]}
    committed = {row[0] for row in db.execute("SELECT piece FROM kiln_batches")}
    decided = {row[0] for row in db.execute("SELECT kiln FROM kiln_runs")}
    excluded, overlong, eligible = [], [], []
    for spec in request["pieces"]:
        reason = classify(spec, states.get(spec["piece"]), kiln, committed)
        if reason:
            excluded.append({"piece": spec["piece"], "reason": reason})
        elif seconds[spec["size"]] > run_seconds:
            overlong.append(spec)
        else:
            eligible.append(spec)
    batches = pack(eligible, seconds)
    chosen = batches[0] if batches else None
    loaded = set(chosen["pieces"]) if chosen else set()
    future = sorted((row for row in rows if row["kind"] == "kiln" and row["id"] != kiln["id"]
                     and row["start_at"] >= kiln["start_at"]),
                    key=lambda row: (row["start_at"], row["id"]))
    missed = []
    pending = [(spec, "batch_exceeds_run_duration") for spec in overlong]
    pending += [(spec, "capacity_full") for spec in eligible if spec["piece"] not in loaded]
    for spec, reason in sorted(pending, key=lambda item: item[0]["piece"]):
        missed.append({"piece": spec["piece"], "reason": reason,
                       "handoffs": piece_handoffs(db, spec["piece"]),
                       "disposition": disposition(spec, seconds, future, states, decided)})
    result = {"run_id": request["run_id"], "kiln": kiln["id"], "version": active["version"],
                  "known_at": request["known_at"], "start_at": kiln["start_at"],
                  "end_at": kiln["end_at"], "run_seconds": run_seconds,
                  "status": "loaded" if chosen else "no_load",
                  "batches": [chosen] if chosen else [], "missed": missed,
                  "excluded": sorted(excluded, key=lambda item: item["piece"])}
    db.execute("INSERT INTO kiln_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (request["run_id"], digest, kiln["id"], active["version"], request["known_at"],
                kiln["start_at"], kiln["end_at"], encode(result)))
    if chosen:
        db.executemany("INSERT INTO kiln_batches VALUES (?, ?, ?, ?, ?, ?)",
                       [(piece, request["run_id"], chosen["temperature"], chosen["finish"],
                         chosen["size"], chosen["fire_seconds"]) for piece in chosen["pieces"]])
    return result


def inspect(db, data):
    feeds.fields(data, ("run_id",))
    identity = feeds.token(data["run_id"], "run_id")
    row = db.execute("SELECT result FROM kiln_runs WHERE run_id=?", (identity,)).fetchone()
    if not row:
        raise ServiceError(404, "run_unknown", "No kiln run arrangement with this identifier")
    return json.loads(row["result"])
