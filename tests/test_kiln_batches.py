"""Verify kiln batch orchestration: co-loading rules, run idempotency and read-back latency."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError


def slot(identity, kind, start, end, buffer=0, finishes=("matte", "gloss"), dimension=60):
    return {"id": identity, "kind": kind, "room": "south", "finishes": list(finishes),
            "max_dimension": dimension, "start_at": start, "end_at": end,
            "buffer": buffer, "priority": 5}


def candidate(piece, size="small", temperature="cone-6", finish="matte", ware_cm=12):
    return {"piece": piece, "finish": finish, "temperature": temperature,
            "ware_cm": ware_cm, "size": size}


class KilnWorkbench(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "kiln.sqlite3", configure, ACTIONS, REPLAY_ACTIONS)
        self.known = 1796685000
        self.events = {}
        self.tick = 0
        rows = [
            slot("bench-N", "bench", 1796683800, 1796684600, buffer=60),
            slot("rack-N", "rack", 1796684500, 1796687000, buffer=60),
            slot("kiln-night", "kiln", 1796690000, 1796693600),  # 3600s night run
            slot("kiln-late", "kiln", 1796691000, 1796694600),   # 3600s same night
            slot("kiln-dawn", "kiln", 1796697200, 1796704400),   # 7200s next morning
            slot("kiln-next", "kiln", 1796710000, 1796717200),   # 7200s next evening
        ]
        self.app.dispatch("stage-glaze-room-calendar", {"feed": "kiln-feed", "rows": rows})
        self.app.dispatch("publish-glaze-room-calendar",
                          {"feed": "kiln-feed", "expected_version": 0, "reason": "发布晚班窑次日历"})

    def record(self, subject, status="ready", ready_at=1796680000):
        self.tick += 1
        at = 1796680100 + self.tick
        result = self.app.dispatch("record-clay-piece-progress", {
            "fact_id": f"fact-{self.tick}", "subject": subject, "recorded_at": at,
            "effective_at": at, "state": {"kind": "piece", "status": status, "ready_at": ready_at},
            "expected_event": self.events.get(subject, 0)})[0]
        self.events[subject] = result["event"]
        return result

    def arrange(self, run_id="run-1", kiln="kiln-night", pieces=(), **overrides):
        data = {"run_id": run_id, "kiln": kiln, "known_at": self.known,
                "small_seconds": 2700, "large_seconds": 5400, "pieces": list(pieces)}
        data.update(overrides)
        return self.app.dispatch("arrange-kiln-batch", data)[0]

    def glaze_handoff(self, piece, handoff, ware_cm=48):
        self.record(piece)
        plan = self.app.dispatch("recommend-glaze-turnover", {
            "plan_id": f"plan-{piece}", "known_at": 1796680200, "start_at": 1796683900,
            "end_at": 1796687000, "piece": piece, "room": "south", "finish": "matte",
            "ware_cm": ware_cm, "bench_seconds": 200, "dry_minimum": 300, "dry_maximum": 900})[0]
        self.app.dispatch("open-glaze-turnover", {
            "plan_id": f"plan-{piece}", "option_id": plan["options"][0]["id"],
            "handoff": handoff, "actor": "op-lin", "at": 1796680300})
        return self.app.dispatch("review-glaze-turnover", {
            "handoff": handoff, "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": 1796680400, "note": "复核釉烧前交接"})[0]


class BatchRuleTests(KilnWorkbench):
    def test_pairs_small_pieces_and_reroutes_large_with_handoff_intact(self):
        self.record("cup-s1")
        self.record("cup-s2")
        self.record("cup-wet", status="wet")
        self.glaze_handoff("vase-l1", "vase-handoff")
        result = self.arrange(pieces=[
            candidate("cup-s1", ware_cm=12), candidate("cup-s2", ware_cm=14),
            candidate("vase-l1", size="large", ware_cm=48), candidate("cup-wet", ware_cm=10)])
        self.assertEqual(result["status"], "loaded")
        self.assertEqual(result["batches"], [{"pieces": ["cup-s1", "cup-s2"], "size": "small",
                                              "temperature": "cone-6", "finish": "matte",
                                              "fire_seconds": 2700}])
        self.assertEqual(result["missed"], [{
            "piece": "vase-l1", "reason": "batch_exceeds_run_duration", "handoffs": ["vase-handoff"],
            "disposition": {"kind": "next_firing", "kiln": "kiln-dawn",
                            "start_at": 1796697200, "end_at": 1796704400}}])
        self.assertEqual(result["excluded"], [{"piece": "cup-wet", "reason": "not_dry_enough"}])
        shown = self.app.dispatch("inspect-handoff", {"handoff": "vase-handoff"})[0]
        self.assertEqual(shown["state"], "approved")
        claims = self.app.dispatch("inspect-claimed-slots", {
            "start_at": 1796683900, "end_at": 1796687000, "subject": "vase-l1"})[0]
        self.assertEqual(len(claims["claims"]), 1)
        self.assertEqual(self.app.dispatch("inspect-kiln-batch", {"run_id": "run-1"})[0], result)

    def test_third_small_piece_misses_full_run_and_gets_next_firing(self):
        for name in ("cup-s1", "cup-s2", "cup-s3"):
            self.record(name)
        result = self.arrange(pieces=[candidate("cup-s1"), candidate("cup-s2"), candidate("cup-s3")])
        self.assertEqual(result["batches"][0]["pieces"], ["cup-s1", "cup-s2"])
        self.assertEqual([item["piece"] for item in result["missed"]], ["cup-s3"])
        self.assertEqual(result["missed"][0]["reason"], "capacity_full")
        self.assertEqual(result["missed"][0]["disposition"],
                         {"kind": "next_firing", "kiln": "kiln-late",
                          "start_at": 1796691000, "end_at": 1796694600})

    def test_different_temperature_or_glaze_cannot_share_a_batch(self):
        for name in ("cup-a", "cup-b", "cup-c"):
            self.record(name)
        result = self.arrange(pieces=[candidate("cup-a", temperature="cone-6"),
                                      candidate("cup-b", temperature="cone-5"),
                                      candidate("cup-c", finish="gloss")])
        self.assertEqual(len(result["batches"]), 1)
        self.assertEqual(result["batches"][0]["pieces"], ["cup-a"])
        self.assertEqual([item["piece"] for item in result["missed"]], ["cup-b", "cup-c"])
        self.assertEqual({item["reason"] for item in result["missed"]}, {"capacity_full"})

    def test_large_piece_loads_alone_when_run_covers_its_slower_firing(self):
        self.record("vase-l1")
        result = self.arrange(kiln="kiln-dawn",
                              pieces=[candidate("vase-l1", size="large", ware_cm=48)])
        self.assertEqual(result["status"], "loaded")
        self.assertEqual(result["batches"], [{"pieces": ["vase-l1"], "size": "large",
                                              "temperature": "cone-6", "finish": "matte",
                                              "fire_seconds": 5400}])

    def test_large_piece_without_fitting_future_run_is_rescheduled(self):
        self.record("vase-l1")
        result = self.arrange(kiln="kiln-next", large_seconds=80000,
                              pieces=[candidate("vase-l1", size="large", ware_cm=48)])
        self.assertEqual(result["status"], "no_load")
        self.assertEqual(result["missed"][0]["reason"], "batch_exceeds_run_duration")
        self.assertEqual(result["missed"][0]["disposition"], {"kind": "rescheduled"})

    def test_dryness_gate_excludes_unconfirmed_wet_hold_and_future_completion(self):
        self.record("cup-hold", status="hold")
        self.record("cup-future", ready_at=1796680900)
        result = self.arrange(pieces=[candidate("cup-missing"), candidate("cup-hold"),
                                      candidate("cup-future", ware_cm=11)])
        reasons = {item["piece"]: item["reason"] for item in result["excluded"]}
        self.assertEqual(reasons, {"cup-missing": "dryness_unconfirmed",
                                   "cup-hold": "not_dry_enough",
                                   "cup-future": "completion_timestamp_in_future"})
        self.assertEqual((result["status"], result["batches"], result["missed"]), ("no_load", [], []))
        self.assertEqual(self.arrange(pieces=[candidate("cup-missing"), candidate("cup-hold"),
                                              candidate("cup-future", ware_cm=11)]), result)

    def test_oversize_or_foreign_glaze_is_excluded(self):
        self.record("cup-wide")
        self.record("cup-ash")
        result = self.arrange(pieces=[candidate("cup-wide", ware_cm=80),
                                      candidate("cup-ash", finish="ash")])
        reasons = {item["piece"]: item["reason"] for item in result["excluded"]}
        self.assertEqual(reasons, {"cup-wide": "ware_too_large", "cup-ash": "finish_unsupported"})


class RunIntegrityTests(KilnWorkbench):
    def test_retry_keeps_one_run_and_decided_batches_untouched(self):
        self.record("cup-s1")
        self.record("cup-s2")
        pieces = [candidate("cup-s1"), candidate("cup-s2")]
        first = self.arrange(pieces=pieces)
        self.assertEqual(self.arrange(pieces=pieces), first)
        with self.app.storage.connection() as db:
            runs = db.execute("SELECT count(*) FROM kiln_runs").fetchone()[0]
            batches = db.execute("SELECT count(*) FROM kiln_batches").fetchone()[0]
        self.assertEqual((runs, batches), (1, 2))
        with self.assertRaises(ServiceError) as failure:
            self.arrange(pieces=pieces, small_seconds=3000)
        self.assertEqual(failure.exception.code, "run_conflict")
        with self.assertRaises(ServiceError) as failure:
            self.arrange(run_id="run-2", pieces=[candidate("cup-s9")])
        self.assertEqual(failure.exception.code, "kiln_already_arranged")

    def test_decided_result_ignores_later_facts_and_feed_versions(self):
        self.record("cup-s1")
        self.record("cup-s2")
        first = self.arrange(pieces=[candidate("cup-s1"), candidate("cup-s2")])
        self.record("cup-s1", status="hold")
        rows = [slot("kiln-night", "kiln", 1796690000, 1796693600)]
        self.app.dispatch("stage-glaze-room-calendar", {"feed": "next-feed", "rows": rows})
        self.app.dispatch("publish-glaze-room-calendar",
                          {"feed": "next-feed", "expected_version": 1, "reason": "换版"})
        self.assertEqual(self.app.dispatch("inspect-kiln-batch", {"run_id": "run-1"})[0], first)

    def test_committed_piece_cannot_be_arranged_again(self):
        for name in ("cup-s1", "cup-s2", "cup-s3"):
            self.record(name)
        self.arrange(pieces=[candidate("cup-s1"), candidate("cup-s2")])
        result = self.arrange(run_id="run-2", kiln="kiln-dawn",
                              pieces=[candidate("cup-s1"), candidate("cup-s3")])
        self.assertEqual(result["excluded"], [{"piece": "cup-s1", "reason": "already_committed"}])
        self.assertEqual(result["batches"][0]["pieces"], ["cup-s3"])

    def test_next_firing_skips_runs_that_already_have_decided_batches(self):
        self.record("vase-l1")
        self.record("cup-s1")
        self.record("cup-s2")
        self.record("vase-l2")
        first = self.arrange(run_id="run-1", kiln="kiln-night",
                             pieces=[candidate("vase-l1", size="large", ware_cm=48)])
        self.assertEqual(first["missed"][0]["disposition"]["kiln"], "kiln-dawn")
        self.arrange(run_id="run-2", kiln="kiln-dawn", pieces=[candidate("cup-s1"), candidate("cup-s2")])
        third = self.arrange(run_id="run-3", kiln="kiln-late",
                             pieces=[candidate("vase-l2", size="large", ware_cm=48)])
        self.assertEqual(third["missed"][0]["disposition"]["kiln"], "kiln-next")
        self.assertEqual(self.app.dispatch("inspect-kiln-batch", {"run_id": "run-1"})[0], first)

    def test_closed_kiln_rejects_arrangement(self):
        self.record("cup-s1")
        self.app.dispatch("record-clay-piece-progress", {
            "fact_id": "slot-close", "subject": "kiln-night", "recorded_at": 1796680200,
            "effective_at": 1796680200, "state": {"kind": "slot", "open": False},
            "expected_event": 0})
        with self.assertRaises(ServiceError) as failure:
            self.arrange(pieces=[candidate("cup-s1")])
        self.assertEqual(failure.exception.code, "kiln_unavailable")

    def test_unknown_or_non_kiln_slot_is_rejected(self):
        self.record("cup-s1")
        with self.assertRaises(ServiceError) as failure:
            self.arrange(kiln="kiln-missing", pieces=[candidate("cup-s1")])
        self.assertEqual(failure.exception.code, "kiln_unknown")
        with self.assertRaises(ServiceError) as failure:
            self.arrange(kiln="bench-N", pieces=[candidate("cup-s1")])
        self.assertEqual(failure.exception.code, "invalid_action_input")

    def test_request_validation(self):
        self.record("cup-s1")
        with self.assertRaises(ServiceError):
            self.arrange(pieces=[candidate("cup-s1"), candidate("cup-s1")])
        with self.assertRaises(ServiceError):
            self.arrange(pieces=[candidate("cup-s1")], small_seconds=3000, large_seconds=2000)
        with self.assertRaises(ServiceError):
            self.arrange(pieces=[candidate("cup-s1", size="medium")])
        with self.assertRaises(ServiceError):
            self.arrange(pieces=[candidate("cup-s1")], known_at=1796690001)
        with self.assertRaises(ServiceError):
            self.arrange(pieces=[])

    def test_kiln_rows_do_not_leak_into_glaze_turnover_planning(self):
        self.record("bowl-1")
        plan = self.app.dispatch("recommend-glaze-turnover", {
            "plan_id": "glaze-1", "known_at": 1796680200, "start_at": 1796683900,
            "end_at": 1796687000, "piece": "bowl-1", "room": "south", "finish": "matte",
            "ware_cm": 20, "bench_seconds": 200, "dry_minimum": 300, "dry_maximum": 900})[0]
        self.assertEqual(plan["status"], "recommendations")
        self.assertFalse(any(key.startswith("kiln-") for key in plan["omissions"]))
        capacity = self.app.dispatch("inspect-glaze-room-capacity", {
            "room": "south", "start_at": 1796680000, "end_at": 1796720000,
            "known_at": self.known})[0]
        self.assertEqual(capacity["schedule"]["kiln"],
                         ["kiln-dawn", "kiln-late", "kiln-next", "kiln-night"])


class ReadBackLatencyTests(KilnWorkbench):
    def test_concurrent_readback_p95_stays_under_two_seconds(self):
        self.record("cup-s1")
        self.record("cup-s2")
        self.arrange(pieces=[candidate("cup-s1"), candidate("cup-s2")])
        expected = self.app.dispatch("inspect-kiln-batch", {"run_id": "run-1"})[0]
        latencies = []

        def read_back():
            started = time.perf_counter()
            result = self.app.dispatch("inspect-kiln-batch", {"run_id": "run-1"})[0]
            latencies.append(time.perf_counter() - started)
            return result

        with ThreadPoolExecutor(max_workers=32) as pool:
            results = list(pool.map(lambda _: read_back(), range(32 * 8)))
        self.assertTrue(all(result == expected for result in results))
        ordered = sorted(latencies)
        p95 = ordered[int(0.95 * len(ordered)) - 1]
        self.assertLess(p95, 2.0, f"read-back P95 {p95:.3f}s exceeds 2s")


if __name__ == "__main__":
    unittest.main()
