"""CMU14: history must improve ordering without weakening the required evidence."""

import json
import contextlib
import io
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
from textwrap import dedent
import unittest
from unittest.mock import patch
from ci_selection import may_select, select_shards

from adaptive_ci import (ACCOUNT_SLOTS, FREE_SLOTS, LANE_BUDGET, LANE_LIMIT, MAX_LANES, POLICY, artifact_fingerprint, baseline_changes, collect, dependency_priority, plan_run,
                         execute, execute_group, fingerprint, group_seconds, history_inputs, priority_fixtures, reusable, save_json,
                         split_heavy)


class AdaptiveCiTests(unittest.TestCase):
    def test_plan_schedules_only_selected_groups_and_unit_fixture_changes_skip_gameplay(self):
        feature = "Content.CMU/Shared/Yautja/WeaponSystem.cs"
        unit = "Content.Tests/Shared/WeaponTest.cs"
        files = {feature: "class WeaponSystem {}",
                 unit: "namespace Content.Tests.Shared; class WeaponTest { [Test] void Example() {} }"}
        for event in ("pull_request", "push", "merge_group"):
            for path, expected in ((feature, ["yautja"]), (unit, [])):
                with self.subTest(event=event, path=path), tempfile.TemporaryDirectory() as directory, \
                        patch.dict(os.environ, {"CMU_CI_STATE": directory}), \
                        patch("adaptive_ci.history_inputs", return_value={}), \
                        patch("adaptive_ci.git", return_value="a" * 40), \
                        patch("adaptive_ci.source_graph_inputs", return_value=(files, False)):
                    result = plan_run(dict(build=True, unit=True, gameplay=True, reason=""), [path], event,
                                      [dict(name="yautja", filter="FullyQualifiedName~CMU14.Yautja."),
                                       dict(name="medical", filter="FullyQualifiedName~CMU14.Medical.")])
                    plan = json.loads((Path(directory) / "plan.json").read_text())
                    self.assertEqual([s["name"] for s in plan["shards"]], expected)
                    self.assertEqual([lane["name"] for lane in result["matrix"]["lane"]], expected)
                    self.assertEqual(result["gameplay"], bool(expected))
                    self.assertEqual(plan["selected"]["gameplay"], bool(expected))
                    self.assertEqual(result["unit"], path == unit)
                    self.assertEqual(len(result["matrix"]["lane"]), len(expected))

    def test_feature_selection_honors_exclusions_and_includes_shared_consumers(self):
        shards = [dict(name="yautja", filter="FullyQualifiedName~CMU14.Yautja."),
                  dict(name="medical", filter="FullyQualifiedName~CMU14.Medical."),
                  dict(name="other", filter="FullyQualifiedName~CMU14. & FullyQualifiedName!~CMU14.Yautja. & FullyQualifiedName!~CMU14.Medical.")]
        path = "Content.CMU/Shared/Yautja/SharedItemSystem.cs"
        files = {path: "class SharedItemSystem {}"}
        self.assertEqual(select_shards([path], shards, files, [], True), {"yautja"})
        self.assertEqual(select_shards([path], shards, files,
                         ["Content.IntegrationTests.CMU14.Medical.TreatmentTest"], True), {"yautja", "medical"})
        for paths, source, complete in (([path], files, False), ([path], {}, True),
                                      (["Content.Shared/EntitySystem.cs"], {}, True),
                                      (["Resources/Prototypes/items.yml"], {}, True)):
            self.assertEqual(select_shards(paths, shards, source, [], complete), {"yautja", "medical", "other"})

    def test_affected_nightly_fixtures_run_without_policy_exclusion_or_unrelated_sweeps(self):
        from ci import select_tests
        shared = "Content.Shared/Storage/SharedRules.cs"
        unrelated = "Content.Shared/Storage/OtherRules.cs"
        unit = "Content.Tests/Shared/IndependentTest.cs"
        fixtures = {
            "Content.IntegrationTests/Tests/EntityTest.cs": "Content.IntegrationTests.Tests.EntityTest",
            "Content.IntegrationTests/Tests/Localization/LocalizedDatasetPrototypeTest.cs":
                "Content.IntegrationTests.Tests.Localization.LocalizedDatasetPrototypeTest",
            "Content.IntegrationTests/Tests/GameRules/AntagGhostRoleTest.cs":
                "Content.IntegrationTests.Tests.GameRules.AntagGhostRoleTest",
        }
        entity_fixture = fixtures["Content.IntegrationTests/Tests/EntityTest.cs"]
        sweeps = {
            "nightly_affected_entity_maps": "SpawnAndDeleteAllEntitiesOnDifferentMaps",
            "nightly_affected_entity_dirty": "SpawnAndDirtyAllEntities",
            "nightly_affected_entity_count": "SpawnAndDeleteEntityCountTest",
        }
        files = {shared: "namespace Shared; class SharedRules {}",
                 unrelated: "namespace Shared; class OtherRules {}",
                 unit: "namespace Content.Tests.Shared; class IndependentTest { [Test] void Example() {} }"}
        for path, fixture in fixtures.items():
            namespace, name = fixture.rsplit(".", 1)
            files[path] = (f"using Shared; namespace {namespace}; class {name} "
                           "{ [Test] void Example() { SharedRules rules; } }")
        scenarios = [(path, False, [fixture], {"nightly_affected"}) for path, fixture in fixtures.items()]
        scenarios += [(shared, False, sorted(fixtures.values()), {"storage", "nightly_affected"}),
                      (unrelated, False, [], {"storage"}), (unit, False, [], set()),
                      ("README.md", False, [], set()),
                      (next(iter(fixtures)), True, [next(iter(fixtures.values()))],
                       {"storage", "round", "nightly_affected"})]
        for path, partial, expected, groups in scenarios:
            groups = groups | (sweeps.keys() if entity_fixture in expected else set())
            with self.subTest(path=path, partial=partial), tempfile.TemporaryDirectory() as directory, \
                    patch.dict(os.environ, {"CMU_CI_STATE": directory}), \
                    patch("adaptive_ci.history_inputs", return_value={}), \
                    patch("adaptive_ci.git", return_value="a" * 40), \
                    patch("adaptive_ci.source_graph_inputs", return_value=(files, partial)):
                result = plan_run(select_tests("pull_request", [path]), [path], "pull_request",
                                  [dict(name="storage", filter="FullyQualifiedName~Content.IntegrationTests.Tests.Storage."),
                                   dict(name="round", filter="FullyQualifiedName~Content.IntegrationTests.Tests.GameRules.")])
                plan = json.loads((Path(directory) / "plan.json").read_text())
                self.assertEqual({s["name"] for s in plan["shards"]}, groups)
                self.assertEqual({lane["name"] for lane in result["matrix"]["lane"]}, groups)
                self.assertEqual(result["gameplay"], bool(groups))
                if expected:
                    nightly = next(s for s in plan["shards"] if s["name"] == "nightly_affected")
                    selection = " | ".join("FullyQualifiedName~" + fixture + "." for fixture in expected)
                    if entity_fixture in expected:
                        selection = "(" + selection + ")" + "".join(
                            " & FullyQualifiedName!=" + entity_fixture + "." + method for method in sweeps.values())
                        for name, method in sweeps.items():
                            sweep = next(s for s in plan["shards"] if s["name"] == name)
                            self.assertEqual(sweep["filter"],
                                             f"(FullyQualifiedName~{entity_fixture}. & Name={method})")
                    self.assertEqual(nightly["filter"], "(" + selection + ")")
                    for shard in plan["shards"]:
                        if shard["name"].startswith("nightly_affected"):
                            self.assertEqual((shard["workers"], shard["hang"]), (1, "20m"))

    def test_integration_fixture_selection_retains_name_split_shards_and_shared_helpers_run_all(self):
        shards = [dict(name="a", filter="FullyQualifiedName~Tests.FeatureTest. & Name~One"),
                  dict(name="b", filter="FullyQualifiedName~Tests.FeatureTest. & Name!~One"),
                  dict(name="other", filter="FullyQualifiedName~Tests.OtherTest.")]
        path = "Content.IntegrationTests/Tests/FeatureTest.cs"
        files = {path: ('// namespace Wrong; class OtherTest {}\n'
                        'namespace Tests; class FeatureTest { [Test] public void One() { '
                        'var prose = "class OtherTest {}"; } /* class OtherTest {} */ }')}
        self.assertEqual(select_shards([path], shards, files, [], True), {"a", "b"})
        self.assertEqual(select_shards([path], shards, files, [], False), {"a", "b", "other"})
        self.assertEqual(select_shards(["Content.IntegrationTests/PoolManager.cs"], shards, {}, [], True),
                         {"a", "b", "other"})

    def test_baseline_includes_intermediate_failed_revision_and_deletions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.check_output(["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                                                *args], cwd=root, stderr=subprocess.DEVNULL).decode().strip()
            git("init")
            (root / "old.cs").write_text("green")
            git("add", "."); git("commit", "-m", "green")
            baseline = git("rev-parse", "HEAD")
            (root / "old.cs").unlink()
            (root / "new.cs").write_text("failed revision")
            git("add", "."); git("commit", "-m", "failed revision")
            (root / "README.md").write_text("latest commit only changes documentation")
            git("add", "."); git("commit", "-m", "latest")
            self.assertEqual(set(baseline_changes(baseline, root)), {"old.cs", "new.cs", "README.md"})

    def test_dependency_closure_follows_types_events_and_prototype_parents_through_cycles(self):
        files = {
            "Content.Shared/Event.cs": "class WoundEvent {}",
            "Content.Shared/Helper.cs": "using Helpers; class MedicalHelper { WoundEvent ev; MedicalSystem owner; void Run() { ev.IsUsable(); } }",
            "Content.Shared/Extensions.cs": "namespace Helpers; static class Rules { public static bool IsUsable<T>(this T value) => true; }",
            "Content.Shared/System.cs": "class MedicalSystem { MedicalHelper helper; }",
            "Content.IntegrationTests/MedicalTest.cs": "namespace Tests; class MedicalTest { MedicalSystem system; }",
            "Resources/Prototypes/base.yml": "- type: entity\n  id: ParentItem\n",
            "Resources/Prototypes/child.yml": "- type: entity\n  id: ChildItem\n  parent: ParentItem\n",
            "Content.Tests/PrototypeTest.cs": 'namespace Tests; class PrototypeTest { string id = "ChildItem"; }',
            "Content.Tests/UnrelatedTest.cs": "namespace Tests; class UnrelatedTest { void Run() { value.IsUsable(); } }",
        }
        self.assertEqual(dependency_priority(files, ["Content.Shared/Event.cs"]), ["Tests.MedicalTest"])
        self.assertEqual(dependency_priority(files, ["Content.Shared/Extensions.cs"]), ["Tests.MedicalTest"])
        self.assertEqual(dependency_priority(files, ["Resources/Prototypes/base.yml"]), ["Tests.PrototypeTest"])

    def test_system_change_reaches_tests_using_spawned_components_without_naming_the_system(self):
        path = "Content.CMU/Shared/Fob/CrateSystem.cs"
        files = {path: "class CrateSystem { SharedRules rules; SubscribeLocalEvent<CrateComponent, OpenEvent>(OnOpen); }",
                 "Content.Shared/Storage/SharedRules.cs": "class SharedRules {}",
                 "Content.CMU/Shared/Fob/CrateComponent.cs": "class CrateComponent {}",
                 "Resources/Prototypes/crate.yml": "- type: entity\n  id: MyCrate\n  components:\n  - type: Crate\n",
                 "Content.IntegrationTests/CrateTest.cs": 'namespace Tests; class CrateTest { Spawn("MyCrate"); }',
                 "Content.IntegrationTests/UnrelatedTest.cs": "namespace Tests; class UnrelatedTest {}"}
        self.assertEqual(dependency_priority(files, [path]), ["Tests.CrateTest"])
        self.assertEqual(dependency_priority(files, ["Content.Shared/Storage/SharedRules.cs"]), ["Tests.CrateTest"])

    def test_dependency_graph_does_not_confuse_comments_nested_ids_or_other_namespaces_with_types(self):
        path = "Content.CMU/Shared/Fob/CrateSystem.cs"
        files = {
            path: 'namespace Feature; class CrateSystem { SubscribeLocalEvent<CrateComponent, OpenEvent>(OnOpen); }',
            "Content.CMU/Shared/Fob/CrateComponent.cs": 'namespace Feature; class CrateComponent {}',
            "Resources/Prototypes/crates.yml": '- type: entity\n  id: Crate\n  components:\n  - type: Crate\n    items:\n    - id: Welder\n- type: entity\n  id: OtherCrate\n',
            "Content.Server.Database/Model.cs": 'namespace Database; class Server { string role = "Crate"; } // record the incident',
            "Content.IntegrationTests/CrateTest.cs": 'namespace Tests; class CrateTest { [Test] void Example() { Spawn("Crate"); } }',
            "Content.IntegrationTests/OtherTest.cs": 'namespace Tests; class OtherTest { [Test] void Example() { Server.Run(); Spawn("Welder"); Spawn("OtherCrate"); } }',
        }
        self.assertEqual(dependency_priority(files, [path]), ["Tests.CrateTest"])

    def test_partial_history_prioritizes_failures_without_replacing_split_timings(self):
        histories = {
            "baseline": {"source_sha": "a" * 40, "complete": True, "records": {
                "heavy": {"seconds": 400}, "heavy_1": {"seconds": 400}}},
            "latest": {"complete": False, "records": {"heavy_1": {
                "seconds": 10, "status": 1,
                "cases": [dict(fixture="Feature.Failed", outcome="Failed", seconds=10)],
            }}},
        }
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"CMU_CI_STATE": directory}), \
                patch("adaptive_ci.history_inputs", return_value=histories), \
                patch("adaptive_ci.baseline_changes", return_value=[]), \
                patch("adaptive_ci.git", return_value="a" * 40):
            plan_run(dict(build=True, unit=True, gameplay=True, reason=""), None, "push",
                     [dict(name="heavy", filter="FullyQualifiedName~Feature.")])
            plan = json.loads((Path(directory) / "plan.json").read_text())
            shard, = plan["shards"]
            self.assertEqual(shard["seconds"], 800)
            self.assertEqual(shard["priority"], ["Feature.Failed"])
            self.assertEqual(shard["rank"], 0)

    def test_split_covers_each_fixture_once(self):
        cases = [dict(fixture=f"Feature.{name}", seconds=seconds)
                 for name, seconds in zip("ABCD", (900, 650, 650, 750))]
        heavy = dict(name="heavy", filter="FullyQualifiedName~Feature.", rank=2,
                     seconds=2950, priority=[])
        pieces = split_heavy([heavy], {"heavy": dict(seconds=2950, cases=cases)})
        for case in cases:
            self.assertEqual(sum(may_select(piece["filter"], case["fixture"]) for piece in pieces), 1)

    def test_long_groups_split_by_recorded_time_and_keep_unrecorded_tests(self):
        cases = [dict(fixture=f"Feature.{name}", seconds=seconds) for name, seconds in zip("ABCD", (900, 300, 300, 900))]
        heavy = dict(name="heavy", filter="FullyQualifiedName~Feature.", workers=1, hang="20m", rank=1, seconds=1800,
                     priority=["Feature.A", "Feature.Unseen"])
        small = dict(name="small", filter="FullyQualifiedName~Feature.", workers=2, hang="5m", rank=2, seconds=300, priority=[])
        pieces = split_heavy([heavy, small], {"heavy": dict(seconds=2400, cases=cases)})
        self.assertEqual([p["name"] for p in pieces], ["heavy_1", "heavy", "small"])
        self.assertIs(pieces[2], small)
        self.assertEqual([[may_select(p["filter"], f"Feature.{name}.") for name in "ABCD"] for p in pieces[:2]],
                         [[True, True, False, False], [False, False, True, True]])
        self.assertEqual([p["name"] for p in pieces[:2] if may_select(p["filter"], "Feature.New.")], ["heavy"])
        self.assertEqual([p["priority"] for p in pieces[:2]], [["Feature.A"], ["Feature.Unseen"]])
        # The final range stays with the parent, so both pieces carry a 1200 s estimate here.
        self.assertEqual([p["seconds"] for p in pieces[:2]], [1200, 1200])
        self.assertEqual((pieces[0]["workers"], pieces[0]["hang"], pieces[0]["rank"]), (1, "20m", 1))
        history = {p["name"]: dict(seconds=p["seconds"], cases=[c for c in cases if may_select(p["filter"], c["fixture"] + ".")])
                   for p in pieces[:2]}
        self.assertEqual(group_seconds(dict(history, heavier=dict(seconds=99), heavy_1x=dict(seconds=1)), "heavy"), 2400)
        self.assertEqual([(p["name"], p["filter"]) for p in split_heavy([dict(heavy, seconds=600)], history)],
                         [(p["name"], p["filter"]) for p in pieces[:2]])
        self.assertEqual(split_heavy([heavy], {"heavy": dict(seconds=2400, cases=[])}), [heavy])
        with self.assertRaises(ValueError):
            plan_run(dict(build=True, unit=True, gameplay=True, reason=""), None, "push",
                     [dict(name="heavy_1", filter="FullyQualifiedName~Feature.")])

    def test_split_pieces_keep_their_recorded_wall_time_as_fixtures_move(self):
        cases = [dict(fixture=f"Feature.{name}", seconds=seconds) for name, seconds in zip("ABCD", (900, 300, 300, 900))]
        heavy = dict(name="heavy", filter="FullyQualifiedName~Feature.", rank=2, seconds=2000, priority=[])
        # Per-test durations leave out the pool work between tests: the part ran 880 s where its
        # durations suggest 1000, the parent 1120 s where they suggest 1000.
        stable = {"heavy": dict(seconds=1120, cases=cases[2:]), "heavy_1": dict(seconds=880, cases=cases[:2])}
        pieces = split_heavy([heavy], stable)
        self.assertEqual([p["name"] for p in pieces], ["heavy_1", "heavy"])
        self.assertEqual([p["seconds"] for p in pieces], [880, 1120])
        # The part is a name prefix and grows as timings drift. B moving into it must not cost the
        # parent a record that still describes most of what the parent runs.
        pieces = split_heavy([heavy], {"heavy": dict(seconds=1120, cases=cases[1:]), "heavy_1": dict(seconds=880, cases=cases[:1])})
        self.assertEqual([p["seconds"] for p in pieces], [880, 1120])
        # A record counts while the piece still runs at least half the fixtures that run timed.
        wide = [dict(fixture=f"Feature.{name}", seconds=seconds) for name, seconds in zip("ABCDEF", (100, 100, 100, 100, 800, 800))]
        history = {"heavy": dict(seconds=2000, cases=wide), "heavy_1": dict(seconds=500, cases=wide[:1]),
                   "heavy_2": dict(seconds=600, cases=wide[4:5])}
        pieces = split_heavy([heavy], history)
        self.assertEqual([round(p["seconds"], 1) for p in pieces], [500, 600, 855.2])
        # A piece the latest run cut has no measured time, so it takes the whole lane budget.
        pieces = split_heavy([heavy], stable, None, {"heavy": dict(seconds=740, status=124, cases=cases[2:3])})
        self.assertEqual([p["seconds"] for p in pieces], [880, 1200])
        # A later cut raises the estimate to at least the observed time.
        pieces = split_heavy([heavy], stable, None, {"heavy": dict(seconds=1500, status=124, cases=cases[2:3])})
        parent = next(piece for piece in pieces if piece["name"] == "heavy")
        self.assertGreaterEqual(parent["seconds"], 1500)
        # Parts without complete records must not hide a cut parent behind its range estimate.
        pieces = split_heavy([heavy], {"heavy": dict(seconds=2000, cases=cases)}, None,
                             {"heavy": dict(seconds=1500, status=124, cases=cases[2:3])})
        parent = next(piece for piece in pieces if piece["name"] == "heavy")
        self.assertGreaterEqual(parent["seconds"], 1500)

    def test_recent_group_timeout_raises_placement_estimate(self):
        passed = {"gameplay": {"seconds": 700}, "gameplay_1": {"seconds": 400}}
        latest = {"gameplay": {"seconds": 1450, "status": 124},
                  "gameplay_1": {"seconds": 0, "status": 124}}
        self.assertEqual(group_seconds(passed, "gameplay", latest), 1850)

    def test_finished_group_in_a_red_run_raises_the_green_estimate(self):
        # Only a green run writes complete history, so while the branch is red the finished groups of
        # red runs are the only fresh measurements of a growing suite. A red run never lowers an estimate.
        passed = {"gameplay": {"seconds": 628, "status": 0}}
        self.assertEqual(group_seconds(passed, "gameplay", {"gameplay": dict(seconds=695, status=0, valid=True)}), 695)
        self.assertEqual(group_seconds(passed, "gameplay", {"gameplay": dict(seconds=500, status=0, valid=True)}), 628)
        self.assertEqual(group_seconds(passed, "gameplay", {"gameplay": dict(seconds=900, status=0, valid=False)}), 628)
        self.assertEqual(group_seconds(passed, "gameplay", {"gameplay": dict(seconds=900, status=1)}), 628)
        self.assertEqual(group_seconds(passed, "gameplay", {"gameplay": dict(seconds=900, status=143)}), 628)
        self.assertEqual(group_seconds(passed, "gameplay", {"gameplay": dict(seconds=900)}), 628)
        cases = [dict(fixture=f"Feature.{name}", seconds=seconds) for name, seconds in zip("ABCD", (900, 300, 300, 900))]
        heavy = dict(name="heavy", filter="FullyQualifiedName~Feature.", rank=2, seconds=2000, priority=[])
        stable = {"heavy": dict(seconds=1120, cases=cases[2:]), "heavy_1": dict(seconds=880, cases=cases[:2])}
        pieces = split_heavy([heavy], stable, None, {"heavy": dict(seconds=1300, status=0, valid=True, cases=cases[2:])})
        self.assertEqual([p["seconds"] for p in pieces], [880, 1300])
        for seconds, observed_cases in ((1000, cases[2:]), (1300, cases[:2])):
            pieces = split_heavy([heavy], stable, None, {
                "heavy": dict(seconds=seconds, status=0, valid=True, cases=observed_cases)})
            self.assertEqual([p["seconds"] for p in pieces], [880, 1120])
        histories = {
            "baseline": {"source_sha": "a" * 40, "complete": True, "records": {
                "heavy": {"seconds": 628, "status": 0}, "small": {"seconds": 100, "status": 0}}},
            "latest": {"complete": False, "records": {
                "heavy": {"seconds": 695, "status": 0, "valid": True},
                "small": {"seconds": 60, "status": 0, "valid": True},
                "failed": {"seconds": 50, "status": 1, "cases": []}}},
        }
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"CMU_CI_STATE": directory}), \
                patch("adaptive_ci.history_inputs", return_value=histories), \
                patch("adaptive_ci.baseline_changes", return_value=[]), \
                patch("adaptive_ci.git", return_value="a" * 40):
            plan_run(dict(build=True, unit=True, gameplay=True, reason=""), None, "push",
                     [dict(name="heavy", filter="FullyQualifiedName~Feature."),
                      dict(name="small", filter="FullyQualifiedName~Other."),
                      dict(name="failed", filter="FullyQualifiedName~Third.")])
            plan = json.loads((Path(directory) / "plan.json").read_text())
            self.assertEqual({s["name"]: s["seconds"] for s in plan["shards"]},
                             {"heavy": 695, "small": 100, "failed": 1200})

    def test_a_group_a_lane_can_absorb_is_not_split(self):
        # Staging #776 recorded `cmu` at 1260 s over its two pieces. Split again at that size and the
        # part takes all but four fixtures, so its record no longer describes it and it gets cut.
        cases = [dict(fixture=f"Feature.{name}", seconds=seconds) for name, seconds in zip("AB", (700, 500))]
        heavy = dict(name="heavy", filter="FullyQualifiedName~Feature.", rank=2, seconds=1300, priority=[])
        pieces = split_heavy([heavy], {"heavy": dict(seconds=1300, cases=cases)})
        self.assertEqual([(p["name"], p["seconds"]) for p in pieces], [("heavy", 1300)])
        pieces = split_heavy([heavy], {"heavy": dict(seconds=1600, cases=cases)})
        self.assertEqual([p["name"] for p in pieces], ["heavy_1", "heavy"])

    def test_unlisted_fixtures_include_linked_sources_and_partially_claimed_namespaces(self):
        namespace = "Content.IntegrationTests.Tests.Storage"
        shards = [dict(name="storage", filter=f"FullyQualifiedName~{namespace}.A."),
                  dict(name="root", filter=""), dict(name="tests_unlisted", filter="")]
        path = "Content.CMU/IntegrationTests/Storage/RenamedFile.cs"
        source = f"namespace {namespace}; class B {{ [Test] void Example() {{}} }}"
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory), \
                patch.dict(os.environ, {"CMU_CI_STATE": directory}), \
                patch("adaptive_ci.history_inputs", return_value={}), \
                patch("adaptive_ci.git", return_value="a" * 40), \
                patch("adaptive_ci.source_graph_inputs", return_value=({path: source}, True)):
            for filename, text in (
                ("Content.IntegrationTests/Tests/Storage/A.cs", source.replace("class B", "class A")),
                (path, source),
                ("Content.IntegrationTests/Tests/Localization/L.cs", source.replace(".Storage", ".Localization")),
                ("Content.IntegrationTests/Tests/Helpers/C.cs", "class C {} // [Test] void Ignored() {}"),
            ):
                file = Path(filename)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text)
            result = plan_run(dict(build=True, unit=False, gameplay=True, reason=""), [path], "pull_request", shards)
            plan = json.loads(Path("plan.json").read_text())
        unlisted = next(s for s in plan["shards"] if s["name"] == "tests_unlisted")
        self.assertEqual(unlisted["filter"], f"(FullyQualifiedName~{namespace}.B.)" + POLICY)
        self.assertTrue(unlisted["cold"])
        self.assertIn("tests_unlisted", [lane["name"] for lane in result["matrix"]["lane"]])

    def test_historical_split_drops_removed_fixtures_and_uses_partial_timings(self):
        shard = dict(name="heavy", filter="FullyQualifiedName~Feature.", seconds=2800, priority=[], cold=True)
        history = {"heavy_1": dict(seconds=1400, cases=[dict(fixture="Feature.Deleted", seconds=1400)]),
                   "heavy": dict(seconds=1400, cases=[dict(fixture="Feature.Old", seconds=1400)])}
        partial = {"heavy": dict(seconds=1400, cases=[dict(fixture="Feature.New", seconds=1400)])}
        current = {"Feature.Old", "Feature.New", "Feature.Unseen"}
        pieces = split_heavy([shard], history, current, partial)
        self.assertEqual([part["name"] for part in pieces], ["heavy_1", "heavy"])
        self.assertFalse(any("Feature.Deleted" in part["filter"] for part in pieces))
        self.assertTrue(may_select(pieces[0]["filter"], "Feature.New"))
        self.assertTrue(may_select(pieces[-1]["filter"], "Feature.Unseen"))
        self.assertFalse(pieces[0]["cold"])
        self.assertTrue(pieces[-1]["cold"])

    def test_matrix_rotates_shared_slots_and_queues_overflow(self):
        shards = [dict(name=f"shard{index}", filter="FullyQualifiedName~Feature.")
                  for index in range(MAX_LANES + 1)]
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"CMU_CI_STATE": directory, "GITHUB_RUN_NUMBER": "2"}), \
                patch("adaptive_ci.history_inputs", return_value={}), \
                patch("adaptive_ci.git", return_value="a" * 40):
            result = plan_run(dict(build=True, unit=False, gameplay=True, reason=""), None, "push", shards)
        lanes = result["matrix"]["lane"]
        self.assertEqual(len({lane["name"] for lane in lanes}), MAX_LANES + 1)
        self.assertEqual([lane["slot"] for lane in lanes], [*range(1, MAX_LANES), 0, 1])

    def test_workflow_runs_every_planned_lane_and_outlasts_its_budget(self):
        lanes = Path(".github/workflows/ci.yml").read_text(encoding="utf-8").split("  integration-tests:", 1)[1]
        lanes = lanes.split("  required-checks:", 1)[0]
        parallel = int(re.search(r"max-parallel:\s*(\d+)", lanes)[1])
        self.assertEqual(parallel, MAX_LANES)
        self.assertLessEqual(parallel + 1 + FREE_SLOTS, ACCOUNT_SLOTS)
        self.assertIn("vars.CMU_GAMEPLAY_RUNNER == 'cmu-gameplay-14' && 'cmu-gameplay-14' || 'ubuntu-latest'", lanes)
        self.assertIn("format('ci-gameplay-slot-{0}', matrix.lane.slot)", lanes)
        self.assertIn("queue: max", lanes)
        self.assertGreater(int(re.search(r"timeout-minutes:\s*(\d+)", lanes)[1]) * 60, LANE_BUDGET)
        self.assertGreater(int(re.search(r"timeout-minutes:\s*(\d+)", lanes)[1]) * 60, LANE_LIMIT)

    def test_stale_estimates_do_not_cut_a_group_to_reserve_time_for_another(self):
        shards = [dict(name=name, filter=f"FullyQualifiedName~Feature.{name}.")
                  for name in ("first", "second")]
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"CMU_CI_STATE": directory, "CI_LANE_DEADLINE": "1980"}), \
                patch("adaptive_ci.history_inputs", return_value={"latest": {"complete": True, "records": {
                    "first": {"status": 0, "seconds": 800}, "second": {"status": 0, "seconds": 700}}}}), \
                patch("adaptive_ci.git", return_value="a" * 40), \
                patch("adaptive_ci.time.time", return_value=60), \
                patch("adaptive_ci.subprocess.check_output", return_value=""), \
                patch("adaptive_ci.artifact_fingerprint", return_value=""), \
                patch("adaptive_ci.os.chdir"), \
                patch("adaptive_ci.execute_group") as run:
            def complete(settings, _priority, _previous, _key, _output):
                elapsed = {"first": 1160, "second": 600}[settings["name"]]
                return 0 if elapsed < settings["timeout"] else 124

            run.side_effect = complete
            result = plan_run(dict(build=True, unit=False, gameplay=True, reason=""), None, "push", shards)
            plan = json.loads((Path(directory) / "plan.json").read_text())
            self.assertEqual([shard["seconds"] for shard in plan["shards"]], [800, 700])
            for lane in result["matrix"]["lane"]:
                self.assertEqual(execute(SimpleNamespace(state=directory, unit=False, lane=lane["name"])), 0)
            self.assertEqual([call.args[0]["name"] for call in run.call_args_list], ["first", "second"])
            run.reset_mock()
            with patch.dict(os.environ, {"CI_LANE_DEADLINE": str(60 + LANE_LIMIT - 1)}), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(execute(SimpleNamespace(state=directory, unit=False, lane="first")), 1)
            run.assert_not_called()
            self.assertIn("Gameplay setup overran before tests started.", output.getvalue())

    def test_retry_keeps_older_master_pushes_without_retrying_test_failures(self):
        workflow = Path(".github/workflows/ci-retry-infra.yml").read_text(encoding="utf-8")
        script = dedent(workflow.split("          script: |\n", 1)[1])
        harness = """
const assert = require('node:assert/strict');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const retry = new AsyncFunction('github', 'context', 'core', process.argv[1]);
async function scenario(event, branch, attempt, lines, expected) {
  const head = { id: 9, owner: { login: 'author' } };
  const run = { id: 1, event, head_branch: branch, head_sha: 'old', head_repository: head,
                status: 'completed', conclusion: 'failure', run_attempt: attempt };
  let retried = 0;
  const github = { paginate: (method) => method(), rest: {
    pulls: { list: () => [{ state: 'open', draft: false, head: { repo: head, sha: 'old' },
                            base: { ref: 'master' }, number: 2 }] },
    actions: {
      getWorkflowRun: () => ({ data: run }),
      listWorkflowRuns: () => ({ data: { workflow_runs: [{ id: 2, head_repository: head }] } }),
      listJobsForWorkflowRunAttempt: () => [{ id: 3, name: 'Tests (first)', conclusion: 'failure',
        steps: [{ name: 'Run gameplay groups', conclusion: 'failure' }] }],
      downloadJobLogsForWorkflowRun: async () => ({
        data: lines.map(line => '2026-11-29T00:00:00Z ' + line).join('\\n')
      }),
      reRunWorkflowFailedJobs: ({ run_id }) => { assert.equal(run_id, run.id); retried++; }
    }
  }};
  await retry(github, { repo: {}, payload: { workflow_run: run } }, { info() {} });
  assert.equal(retried, expected);
}
(async () => {
  const shutdown = '##[error]The runner has received a shutdown signal.';
  const setup = '##[error]Gameplay setup overran before tests started.';
  await scenario('push', 'master', 1, [shutdown], 1);
  await scenario('push', 'master', 1, [setup], 1);
  await scenario('push', 'master', 1, [shutdown, '  Failed Example [1 s]'], 0);
  await scenario('push', 'master', 1, [shutdown, 'first / full: wall-clock timeout after 1800s'], 0);
  await scenario('push', 'master', 2, [setup], 0);
  await scenario('push', 'staging', 1, [shutdown], 0);
  await scenario('pull_request', 'feature', 1, [shutdown], 0);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        subprocess.run(["node", "-e", harness, script], check=True, timeout=10)

    def test_group_phases_share_the_configured_timeout(self):
        status, calls, _ = self.run_sequence([self.result(), self.result()], budget=100)
        self.assertEqual(status, 0)
        self.assertEqual([call.timeout for call in calls], [100, 90])

    def test_exhausted_budget_skips_process_launch_and_records_failure(self):
        for budget, responses in ((0, []), (10, [self.result()])):
            with self.subTest(budget=budget):
                status, calls, observation = self.run_sequence(responses, budget=budget)
                self.assertEqual(len(calls), len(responses))
                self.assertEqual(status, 124)
                self.assertFalse(observation["valid"])

    def test_early_pass_requires_failures_or_measured_small_affected_fixtures(self):
        self.assertEqual(priority_fixtures({}, ["Tests.UnknownCost"]), [])
        record = dict(seconds=100, cases=[dict(fixture="Tests.Failed", outcome="Failed", seconds=60),
                      dict(fixture="Tests.Small", outcome="Passed", seconds=10),
                      dict(fixture="Tests.Expensive", outcome="Passed", seconds=70)])
        self.assertEqual(priority_fixtures(record, ["Tests.Small", "Tests.Expensive"]), ["Tests.Failed", "Tests.Small"])

    def test_pr_history_cannot_authorize_reuse_and_mismatched_metadata_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            meta = dict(id=42, head_sha="a" * 40, event="pull_request", conclusion="success",
                        head_branch="master", head_repository="org/repo")
            data = dict(schema=1, run_id="42", head_sha="a" * 40, source_sha="a" * 40, records={}, complete=True)
            save_json(state / "imports/trusted/history.json", data)
            provenance = dict(repository="org/repo", default_branch="master", trusted=meta)
            save_json(state / "provenance.json", provenance)
            self.assertNotIn("trusted", history_inputs(state))
            meta["event"] = "push"
            save_json(state / "provenance.json", provenance)
            self.assertIn("trusted", history_inputs(state))
            data["source_sha"] = "b" * 40
            save_json(state / "imports/trusted/history.json", data)
            self.assertNotIn("trusted", history_inputs(state))
            (state / "imports/trusted/history.json").write_text("broken download")
            self.assertEqual(history_inputs(state), {})

    def test_reuse_invalidates_on_source_toolchain_and_execution_settings(self):
        plan, settings, environment = dict(source_tree="a" * 40), dict(workers=2, filter="all"), dict(sdk="10", image="v1")
        key = fingerprint(plan, settings, environment)
        record = dict(valid=True, status=0, counters=dict(executed=2), fingerprint=key)
        self.assertTrue(reusable(record, fingerprint(plan, settings, environment)))
        variants = [(dict(source_tree="b" * 40), settings, environment),
                    (plan, dict(workers=1, filter="all"), environment),
                    (plan, dict(workers=2, filter="different"), environment),
                    (plan, settings, dict(sdk="11", image="v1")),
                    (plan, settings, dict(sdk="10", image="v2"))]
        for inputs in variants:
            self.assertFalse(reusable(record, fingerprint(*inputs)))
        self.assertFalse(reusable(dict(record, status=1), key))
        self.assertFalse(reusable(dict(record, counters=dict(executed=0)), key))

    def test_changed_restored_binary_invalidates_reuse_even_when_source_is_identical(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Dependency.dll").write_bytes(b"original dependency")
            previous = artifact_fingerprint([root])
            (root / "Dependency.dll").write_bytes(b"different dependency")
            self.assertNotEqual(artifact_fingerprint([root]), previous)

    def run_sequence(self, responses, priority=None, previous=None, budget=None):
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            def runner(args):
                calls.append(args)
                response = responses[len(calls) - 1]
                save_json(Path(args.log).with_suffix(".json"), response)
                return response["status"]
            settings = dict(name="unit", assembly="unit.dll", filter="FullyQualifiedName~Tests.",
                            timeout=720 if budget is None else budget)
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(Path(directory) / "summary.md")}), \
                    contextlib.redirect_stdout(io.StringIO()):
                status = execute_group(settings, priority or ["Tests.PreviousFailure"], previous or {}, "exact-key",
                                       directory, runner)
            observed = json.loads((Path(directory) / "unit.json").read_text())
            return status, calls, observed

    def result(self, status=0, executed=1):
        return dict(status=status, valid=status == 0 and executed > 0, counters=dict(executed=executed, passed=executed),
                    seconds=10, cases=[])

    def test_successful_priority_is_excluded_from_remainder_and_shares_one_time_budget(self):
        status, calls, observed = self.run_sequence([self.result(), self.result()])
        self.assertEqual(status, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("FullyQualifiedName~Tests.PreviousFailure.", calls[0].command[calls[0].command.index("--filter") + 1])
        self.assertIn("FullyQualifiedName!~Tests.PreviousFailure.", calls[1].command[calls[1].command.index("--filter") + 1])
        self.assertEqual(calls[1].timeout, 710)
        self.assertEqual(observed["counters"]["executed"], 2)

    def test_failed_priority_stays_failed_without_retrying_until_green(self):
        status, calls, observed = self.run_sequence([self.result(status=1)])
        self.assertEqual(status, 1)
        self.assertEqual(len(calls), 1)
        self.assertFalse(observed["valid"])

    def test_ignored_priority_filter_cannot_create_duplicate_success_evidence(self):
        first = dict(self.result(), cases=[dict(id="same-test", outcome="Passed")])
        status, calls, observed = self.run_sequence([first, first])
        self.assertNotEqual(status, 0)
        self.assertFalse(observed["valid"])

    def test_stale_priority_falls_back_to_full_selection_and_both_empty_is_failure(self):
        status, calls, observed = self.run_sequence([self.result(executed=0), self.result()])
        self.assertEqual(status, 0)
        self.assertEqual(calls[1].command[calls[1].command.index("--filter") + 1], "FullyQualifiedName~Tests.")
        self.assertFalse(calls[1].allow_empty)
        status, _, observed = self.run_sequence([self.result(executed=0), self.result(executed=0)])
        self.assertNotEqual(status, 0)
        self.assertFalse(observed["valid"])

    def test_exact_trusted_success_reuses_evidence_without_starting_a_process(self):
        previous = dict(self.result(), fingerprint="exact-key")
        status, calls, observed = self.run_sequence([], previous=previous)
        self.assertEqual(status, 0)
        self.assertEqual(calls, [])
        self.assertTrue(observed["reused"])
        self.assertEqual(observed["counters"]["executed"], 1)

    def test_aggregate_rejects_missing_groups_and_saves_failures_for_next_run(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            state = Path(directory)
            self.assertEqual(collect(SimpleNamespace(state=directory)), 1)
            save_json(state / "plan.json", dict(schema=1, selected=dict(build=True, unit=True, gameplay=True),
                                                shards=[dict(name="gameplay")]))
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(state / "summary.md")}):
                save_json(state / "observations/unit.json", self.result())
                self.assertEqual(collect(SimpleNamespace(state=directory)), 1)
                self.assertIn("gameplay | Missing evidence", (state / "summary.md").read_text(encoding="utf-8"))
                save_json(state / "observations/gameplay.json", self.result(status=1))
                self.assertEqual(collect(SimpleNamespace(state=directory)), 1)
                history = json.loads((state / "history/history.json").read_text())
                self.assertEqual(history["records"]["gameplay"]["status"], 1)
                save_json(state / "observations/gameplay.json", self.result())
                (state / "summary.md").unlink()
                self.assertEqual(collect(SimpleNamespace(state=directory)), 0)
                self.assertFalse((state / "summary.md").exists())


if __name__ == "__main__":
    unittest.main()
