"""build/memory_sampler.py: a process that exits while ``footprint`` reads it is judged by ``ps`` (PKG-4, SAT-2).

``footprint`` reads every tracked pid in one call. A process that exits during the call is
still in its report, as an entry with an ``errors`` list and no ``footprint`` value, and
``footprint`` exits 0 (reproduced with macOS 27.2.1's ``footprint``; ``NO_VALUE`` below is
that entry's shape). The sampler took such a report as one it could not read, so the whole
sample was a gap: B1's 180-minute run failed on two of them, taken while the summary helper
started and exited. The entry is now left out, as a pid that exited before the call is, so
``ps`` judges the pid: confirmed exited, it is left out; alive, it is a gap that fails the
run. A report that cannot be read, a live process with no reading and a required role with
no live, measured process still fail the run.

Played through the real ``Sampler.take()``, ``footprint()``, ``exited()`` and ``verdict()``
from ``test_smoke_memory``'s fake ``ps`` and ``footprint``; the footprints are made up.
"""
import json
import subprocess
import unittest
from pathlib import Path

from tests.test_smoke_memory import FULL, MIB, WORKER, FakeMac, SamplerCase, Step, without

HELPER = 990009
SUMMARIZING = {**FULL, HELPER: (WORKER, "/Apps/Escuchito.app/Contents/MacOS/escuchito-summarize")}
READ = {pid: 50 for pid in FULL}
NO_VALUE = {"name": "process", "translated": False, "page size": 16384,
            "errors": ["mach_vm_page_range_query - (os/kern) invalid argument"],
            "auxiliary": {"phys_footprint_peak": 6980016, "phys_footprint": 6980016}}
UNREADABLE = {"cut short": '{"processes": [{"pid": 990001, "footpr',
              "no process list": '{"errors": []}',
              "a value that is not a number": json.dumps({"processes": [{"pid": pid, "footprint": "50 MB"} for pid in FULL]})}


class MidReadMac(FakeMac):
    """``FakeMac``, where a reading of ``NO_VALUE`` is an entry with no ``footprint`` value, and
    readings that are one of ``UNREADABLE`` are the report ``footprint`` writes as it exits 0."""

    @staticmethod
    def footprint(argv, step):
        report = Path(argv[argv.index("-j") + 1])
        if step.readings in UNREADABLE.values():
            report.write_text(step.readings)
        elif isinstance(step.readings, dict) and NO_VALUE in step.readings.values():
            asked = [int(a) for a in argv[argv.index("-j") + 2:]]
            entries = [{**NO_VALUE, "pid": pid} if step.readings[pid] == NO_VALUE else
                       {"pid": pid, "footprint": step.readings[pid] * MIB} for pid in asked if pid in step.readings]
            report.write_text(json.dumps({"processes": entries, "errors": NO_VALUE["errors"]}))
        else:
            return FakeMac.footprint(argv, step)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


class MidReadCase(SamplerCase):
    mac = MidReadMac

    def faults(self, *steps):
        """The verdict's incomplete samples, as ``(t, faults)``, for a run of ``steps``."""
        result = self.verdict(self.sampled(*steps))
        self.assertFalse(result["ok"], result)
        return [(s["t"], s["faults"]) for s in result["first_incomplete"]]


class ExitedMidReadTest(MidReadCase):
    def test_a_process_that_exits_while_footprint_reads_it_is_left_out_and_the_run_passes(self):
        zombie = {**FULL, HELPER: (WORKER, "(escuchito-summarize)", "Z")}
        for later in (FULL, zombie):
            with self.subTest(later="gone" if later is FULL else "a zombie"):
                sampler = self.sampled(Step("idle-before"), Step("working", SUMMARIZING, {**READ, HELPER: NO_VALUE}, later),
                                       Step("after"))
                result = self.verdict(sampler)
                self.assertTrue(result["ok"], result)
                sample = sampler.samples[1]
                self.assertEqual((sample["gap"], sample["unmeasured"], sample["total_mib"]),
                                 (None, [{"pid": HELPER, "role": "summary helper", "state": "exited"}], 250.0))


class StillFailsTest(MidReadCase):
    def test_a_live_process_whose_entry_has_no_value_fails_and_only_it_is_unread(self):
        faults = self.faults(Step("idle-before"), Step("working", readings={**READ, WORKER: NO_VALUE}), Step("after"))
        self.assertEqual(faults, [(0.0, [f"no reading of the live worker {WORKER}", "no live, measured worker"])])

    def test_a_live_process_with_no_reading_fails_beside_one_that_exited_mid_read(self):
        readings = {**without(READ, WORKER), HELPER: NO_VALUE}
        faults = self.faults(Step("idle-before"), Step("working", SUMMARIZING, readings, FULL), Step("after"))
        self.assertEqual(faults, [(0.0, [f"no reading of the live worker {WORKER}", "no live, measured worker"])])

    def test_a_required_role_that_exits_mid_read_with_none_to_replace_it_fails(self):
        faults = self.faults(Step("idle-before"), Step("working", FULL, {**READ, WORKER: NO_VALUE}, without(FULL, WORKER)),
                             Step("after"))
        self.assertEqual(faults, [(0.0, ["no live, measured worker"])])

    def test_a_report_that_cannot_be_read_fails_and_an_exit_mid_read_beside_it_does_not(self):
        for name, report in UNREADABLE.items():
            with self.subTest(name):
                faults = self.faults(Step("idle-before", at=0),
                                     Step("working", SUMMARIZING, {**READ, HELPER: NO_VALUE}, FULL, at=2),
                                     Step("working", readings=report, at=4), Step("after", at=6))
                self.assertEqual([t for t, _ in faults], [4.0], faults)
                self.assertTrue(faults[0][1][0].startswith("footprint's report cannot be read ("), faults)


if __name__ == "__main__":
    unittest.main()
