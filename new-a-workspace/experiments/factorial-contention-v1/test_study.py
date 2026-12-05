# SPDX-License-Identifier: GPL-2.0
"""Test CPU layout decisions without inference or a live sched_ext loader."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import study
import analysis

sys.path.insert(0, str(study.runtime.TOPOLOGY))
from test_hybrid import detect


def configuration(host, **options):
    settings = {"resources": "auto", "server_cpus": None, "threads": None, "batch_threads": None}
    cpuinfo = "\n\n".join(f"processor : {cpu}\nflags : avx avx2 fma f16c sse4_2"
                          for cpu in host["portable_plan"]["snapshot"]["online_cpus"])
    manifest = {"backend": "openmp", "markers": "state-only", "r_route": "semantic-prefill-reference"}
    with patch.object(study.runtime, "detect", return_value=(host, None)), \
            patch.object(Path, "read_text", return_value=cpuinfo):
        return study.configuration(SimpleNamespace(**(settings | options)), manifest)


class PortableLayoutTests(unittest.TestCase):
    def test_amd_default_placements(self):
        host = detect(p=6, e=0, vendor="AuthenticAMD", hybrid=False)
        effective = configuration(host)
        controller, loads, skipped = study.scenarios(effective)
        self.assertEqual((effective["cpus"], effective["threads"], effective["batch_threads"], controller),
                         ([0, 2, 4, 6, 8, 10], 5, 6, 1))
        self.assertFalse(skipped)
        placements = {load["id"]: [row["cpu"] for row in load["placements"]] for load in loads}
        self.assertEqual(placements["4x20"], [10, 8, 6, 4])
        self.assertEqual(placements["smt-2x20"], [11, 9])

    def test_hybrid_load_priority_and_matched_smt_control(self):
        effective = configuration(detect(), server_cpus="0,2,4,6,8,9", threads=5, batch_threads=6)
        controller, loads, skipped = study.scenarios(effective, "9,8,0,2")
        self.assertNotIn(controller, effective["cpus"])
        self.assertEqual(effective["policy"], "fixed6")
        self.assertFalse(skipped)
        placements = {load["id"]: load["placements"] for load in loads}
        self.assertEqual([(row["cpu"], row["core_type"]) for row in placements["2x20"]],
                         [(9, "E"), (8, "E")])
        self.assertEqual([row["cpu"] for row in placements["smt-pair-direct"]],
                         [row["server_sibling"] for row in placements["smt-2x20"]])
        with self.assertRaisesRegex(RuntimeError, "--load-cpus"):
            study.scenarios(effective, "9,9")

    def test_smt_disabled_small_host_reports_skips(self):
        host = detect(p=3, e=0, hybrid=False, smt=False)
        effective = configuration(host, resources="physical")
        controller, loads, skipped = study.scenarios(effective)
        self.assertEqual((effective["cpus"], controller), ([0, 1], 2))
        self.assertEqual(set(skipped), {"4x20", "smt-2x20"})
        self.assertTrue(any(load["id"] == "2x20" for load in loads))
        with self.assertRaisesRegex(RuntimeError, "스레드"):
            configuration(host, server_cpus="0,1", batch_threads=3)
        one = configuration(host, server_cpus="0")
        _, _, skipped_one = study.scenarios(one)
        self.assertIn("2x20", skipped_one)
        protocol = {"profile": "full", "primary_cells": ["ambient", "2x20"]}
        report = {"status": "COMPLETE", "cells": {"ambient": {}}}
        self.assertEqual(analysis.campaign_verdict(protocol, report), "PRIMARY_CONDITIONS_UNAVAILABLE")

    def test_host_gate_only_reads_boot_and_allowed_cpu_identity(self):
        with patch.object(study, "text", return_value="boot") as read, \
                patch.object(study.os, "sched_getaffinity", return_value={2, 4}):
            host = study.host_identity()
        read.assert_called_once_with("/proc/sys/kernel/random/boot_id", None)
        self.assertEqual(set(host), {"boot_id", "kernel", "allowed"})
        self.assertEqual(host["allowed"], [2, 4])


if __name__ == "__main__":
    unittest.main()
