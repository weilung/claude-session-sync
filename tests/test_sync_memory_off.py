"""config `sync_memory = false`（只同步對話）：sync/status/bootstrap/nudge 一律不碰 memory。

守衛（各有一條會因移除而翻紅的測試）：
  G1 `scan.build_plan(skip_memory=True)` 不規劃、不讀 memory（`_plan_memories` 不被呼叫）。
  G2 `apply_plan` 要 config **與** plan 都開著才處理 memory（含不回報 memory 項、不呼叫 `_apply_project_memory`）。
  G3 `bootstrap.scan_baseline(skip_memory=True)` 不讀 memory（`_mem_names` 不被呼叫）。
  G4 `bootstrap._revalidate` 在 memory 關閉時不比 memory（否則 local 有 memory 就誤判「已變」而中止）。
  G5 `bootstrap.apply_baseline` 在 memory 關閉時清掉 state 裡全部 memory 基線（之後打開須重跑 bootstrap）。
  G6 `nudge` 在 memory 關閉時靜默。
  G7 `apply_plan` 在 memory 關閉時清掉 state 裡全部 memory 基線——否則「開著跑過 → 關掉期間在本機刪一則 →
     不重跑 bootstrap 就打開」會沿用舊基線，把那次刪除判成 local-deleted、寫墓碑傳到別台。
  G8 apply 的逐檔提交（`state.commit_memory(require_baseline=True)`）不從無到有建 memory 基線：專案沒有基線時，
     兩側都有的 identical 不可建出部分基線，否則之後本機單邊的 memory 不經 bootstrap 就被複製上 hub。
     不限 `sync_memory`：清掉基線後打開、與本機從沒 bootstrap 過該專案（預設路徑）是同一條規則。
  G9 memory 關閉時，唯讀指令（`status`、`sync` 預覽、`bootstrap` 預覽）看到 state 還留著 memory 基線就警告，
     而且照舊什麼都不寫（不清基線）；`sync --apply` 會清，不警告。
"""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from claude_session_sync import (apply as apply_mod, bootstrap, cli, config as config_mod, scan,
                                 state as state_mod, tombstone)
from claude_session_sync.config import Config
from claude_session_sync.state import State
from tests import fixtures as fx


def _name_match(local_dir, hub_dirs):
    for hd in hub_dirs:
        if hd.name == local_dir.name:
            return ("match", hd)
    return ("needs-map", None)


def _mem(slug="fact", body="hello"):
    return "\n".join(["---", f"name: {slug}", "description: d", "metadata:", "  type: project",
                      "---", body, ""])


def _tree(root: Path) -> dict[str, bytes]:
    """root 底下所有檔的 {相對路徑: bytes}（比對「完全沒被動過」用）。"""
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class TestConfigSyncMemory(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.p = Path(self._td.name) / "config.toml"

    def tearDown(self):
        self._td.cleanup()

    def test_default_true_when_absent(self):
        self.p.write_text("own_hub = 'H'\n", encoding="utf-8")
        self.assertTrue(config_mod.load(self.p).sync_memory)
        self.assertTrue(Config().sync_memory)

    def test_false(self):
        self.p.write_text("own_hub = 'H'\nsync_memory = false\n", encoding="utf-8")
        self.assertFalse(config_mod.load(self.p).sync_memory)

    def test_quoted_string_rejected(self):
        # 字串 "false" 不可靜默當成 True（同 force_unsafe_lock 的既有規則）。
        self.p.write_text("sync_memory = \"false\"\n", encoding="utf-8")
        with self.assertRaises(config_mod.ConfigError):
            config_mod.load(self.p)

    def test_roundtrip_and_default_not_written(self):
        self.assertNotIn("sync_memory", config_mod.to_toml(Config(own_hub="H")))
        config_mod.save(Config(own_hub="H", sync_memory=False), self.p)
        self.assertIn("sync_memory = false", self.p.read_text(encoding="utf-8"))
        self.assertFalse(config_mod.load(self.p).sync_memory)


class _Harness:
    """已 bootstrap 的 projA：local 有新 memory（會 copy-to-hub）、hub 有新 memory（會 copy-to-local）、
    local 有新 session（會 copy-to-hub）。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.local, self.hub = self.tmp / "local", self.tmp / "hub"
        self.lA, self.hA = self.local / "projA", self.hub / "projA"
        for d in (self.lA / "memory", self.hA / "memory"):
            d.mkdir(parents=True)
        self.state = self.tmp / "state.json"
        # 照 `bootstrap --map projA=projA` 的落地形狀：夾名綁定＋斷言（夾內有 session 時，未斷言的夾名綁定
        # 不被採用，配對授權守衛也會擋下寫入）。
        state_mod.save(State(known_sessions={"projA": set()}, local_sessions={"projA": set()},
                             known_memory={"projA": set()}, local_memory={"projA": set()},
                             local_dir_bindings={"projA": "projA"}, asserted_dirs={"projA"}), self.state)
        tombstone.write_coverage(self.hA)
        (self.lA / "memory" / "loc.md").write_text(_mem("loc"), encoding="utf-8")
        (self.hA / "memory" / "hub.md").write_text(_mem("hub"), encoding="utf-8")
        fx.write_jsonl(fx.linear(), str(self.lA / "s1.jsonl"))

    def tearDown(self):
        self._td.cleanup()

    def _st(self):
        return state_mod.load_or_none(self.state)

    def _plan(self, *, skip_memory):
        return scan.build_plan(self.local, self.hub, self._st(), identity_fn=_name_match,
                               skip_memory=skip_memory)

    def _apply(self, plan, *, sync_memory):
        return apply_mod.apply_plan(plan, local_root=self.local, hub_root=self.hub,
                                    config=Config(own_hub=str(self.hub), sync_memory=sync_memory),
                                    state=self._st(), state_path=str(self.state))

    @staticmethod
    def _mem_action(report, name):
        return next(o for o in report.outcomes if o.kind == "memory" and o.session_id == name).action


class TestBuildPlanSkipMemory(_Harness, unittest.TestCase):
    def test_memories_empty_sessions_kept(self):
        plan = self._plan(skip_memory=True)
        self.assertTrue(plan.memory_disabled)
        pp = next(p for p in plan.projects if p.hub_dir == str(self.hA))
        self.assertEqual(pp.memories, [])
        self.assertFalse(pp.memory_scan_failed)
        self.assertEqual([s.session_id for s in pp.sessions], ["s1"])

    def test_control_memory_planned_when_on(self):
        # 對照組：開著時同一份資料確實有 memory 動作（證明上一條不是因為本來就沒東西）。
        pp = next(p for p in self._plan(skip_memory=False).projects if p.hub_dir == str(self.hA))
        self.assertEqual({m.name for m in pp.memories}, {"loc.md", "hub.md"})

    def test_g1_memory_never_read(self):
        with mock.patch.object(scan, "_plan_memories", side_effect=AssertionError("不該讀 memory")):
            self._plan(skip_memory=True)

    def test_g1_hub_only_project_memory_never_read(self):
        # hub 有、local 沒有的專案（hub-only）走另一條掃描路徑，同樣不讀 memory。
        (self.hub / "projB" / "memory").mkdir(parents=True)
        (self.hub / "projB" / "memory" / "b.md").write_text(_mem("b"), encoding="utf-8")
        on = next(p for p in self._plan(skip_memory=False).projects if p.hub_dir == str(self.hub / "projB"))
        self.assertEqual([m.name for m in on.memories], ["b.md"])     # 對照：開著時這條路徑確實會規劃 memory
        with mock.patch.object(scan, "_plan_memories", side_effect=AssertionError("不該讀 memory")):
            plan = self._plan(skip_memory=True)
        self.assertEqual(next(p for p in plan.projects if p.hub_dir == str(self.hub / "projB")).memories, [])

    def test_mutually_exclusive_with_memory_only(self):
        with self.assertRaises(ValueError):
            scan.build_plan(self.local, self.hub, self._st(), memory_only=True, skip_memory=True)

    def test_format_plan_notice(self):
        self.assertIn("memory 同步已關閉", scan.format_plan(self._plan(skip_memory=True)))
        self.assertNotIn("memory 同步已關閉", scan.format_plan(self._plan(skip_memory=False)))


class TestApplySkipMemory(_Harness, unittest.TestCase):
    def _assert_memory_untouched(self, report, before_local, before_hub):
        self.assertEqual([o for o in report.outcomes if o.kind == "memory"], [])
        self.assertEqual(_tree(self.lA / "memory"), before_local)    # 沒複製、沒建/改 MEMORY.md
        self.assertEqual(_tree(self.hA / "memory"), before_hub)      # 沒推上 hub
        self.assertFalse((self.hA / tombstone.TOMB_DIR / "memory.lock").exists())
        st = self._st()                                              # memory 基線被清空（G7），沒被 reconcile
        self.assertEqual((st.known_memory, st.local_memory), ({}, {}))

    def test_sessions_synced_memory_untouched(self):
        before_l, before_h = _tree(self.lA / "memory"), _tree(self.hA / "memory")
        report = self._apply(self._plan(skip_memory=True), sync_memory=False)
        self.assertTrue((self.hA / "s1.jsonl").exists())             # 對話照常同步
        self._assert_memory_untouched(report, before_l, before_h)
        self.assertFalse(report.reconcile_failed)

    def test_g2_config_off_overrides_plan_with_memories(self):
        # plan 是以 memory 開著算的（含 memory 項），但 config 關著 → 仍完全不碰 memory。
        before_l, before_h = _tree(self.lA / "memory"), _tree(self.hA / "memory")
        report = self._apply(self._plan(skip_memory=False), sync_memory=False)
        self._assert_memory_untouched(report, before_l, before_h)

    def test_g7_off_period_local_delete_not_propagated(self):
        # 開著同步過的 x.md（兩側都有、兩邊基線都認得）→ 關掉 → 關閉期間在本機刪掉 x.md → 跑 sync --apply（關著）
        # → 打開、沒重跑 bootstrap 就 sync --apply：x.md 必須 blocked-no-baseline，不可判 local-deleted 寫墓碑。
        for d in (self.lA, self.hA):
            (d / "memory" / "x.md").write_text(_mem("x"), encoding="utf-8")
        state_mod.update_under_lock(lambda s: (s.known_memory["projA"].add("x.md"),
                                               s.local_memory["projA"].add("x.md")), self.state)
        (self.lA / "memory" / "x.md").unlink()
        self._apply(self._plan(skip_memory=True), sync_memory=False)
        report = self._apply(self._plan(skip_memory=False), sync_memory=True)
        self.assertEqual(next(o for o in report.outcomes if o.kind == "memory" and o.session_id == "x.md").action,
                         "blocked-no-baseline")
        self.assertTrue((self.hA / "memory" / "x.md").exists())
        self.assertIsNone(tombstone.find_memory_tombstone(self.hA, "x.md"))

    def test_g8_reenable_identical_does_not_recreate_baseline(self):
        # 兩側內容相同的 common.md → 關著跑 sync --apply（清掉基線）→ 打開、沒重跑 bootstrap 就連跑兩次 sync --apply：
        # 第一次 common.md 是 identical，但不可藉提交建出 known_memory[projA]；第二次單邊的 loc.md／hub.md 仍不可複製。
        for d in (self.lA, self.hA):
            (d / "memory" / "common.md").write_text(_mem("common"), encoding="utf-8")
        self._apply(self._plan(skip_memory=True), sync_memory=False)
        first = self._apply(self._plan(skip_memory=False), sync_memory=True)
        self.assertEqual(self._mem_action(first, "common.md"), "identical")
        self.assertEqual(self._st().known_memory, {})
        second = self._apply(self._plan(skip_memory=False), sync_memory=True)
        self.assertEqual(self._mem_action(second, "loc.md"), "blocked-no-baseline")
        self.assertEqual(self._mem_action(second, "hub.md"), "blocked-no-baseline")
        self.assertFalse((self.hA / "memory" / "loc.md").exists())
        self.assertFalse((self.lA / "memory" / "hub.md").exists())
        self.assertEqual((self._st().known_memory, self._st().local_memory), ({}, {}))

    def test_g8_reenable_hub_vanished_note_not_copied_back(self):
        # 開著同步過的 x.md（兩側都有、兩邊基線都認得）→ 關閉期間 hub 上的 x.md 不見了 → 關著跑 sync --apply
        # （清掉基線）→ 打開、沒重跑 bootstrap：common.md 的 identical 不可建出部分基線，x.md 不可從 local 複製回 hub。
        for d in (self.lA, self.hA):
            (d / "memory" / "x.md").write_text(_mem("x"), encoding="utf-8")
            (d / "memory" / "common.md").write_text(_mem("common"), encoding="utf-8")
        state_mod.update_under_lock(lambda s: (s.known_memory["projA"].update({"x.md", "common.md"}),
                                               s.local_memory["projA"].update({"x.md", "common.md"})), self.state)
        (self.hA / "memory" / "x.md").unlink()
        self._apply(self._plan(skip_memory=True), sync_memory=False)
        for _ in range(2):
            report = self._apply(self._plan(skip_memory=False), sync_memory=True)
        self.assertEqual(self._mem_action(report, "x.md"), "blocked-no-baseline")
        self.assertFalse((self.hA / "memory" / "x.md").exists())

    def test_g7_drop_failure_is_reported_nonzero(self):
        # 只讓「清 memory 基線」那一次寫 state 失敗；session 的寫入照常（否則 session 那條路自己就會把
        # reconcile_failed 設起來，這條測試就測不到 G7 的失敗處理）。
        real = apply_mod.state_mod.update_under_lock

        def flaky(mutate, *a, **k):
            if getattr(mutate, "__name__", "") == "_clear":
                raise OSError("locked")
            return real(mutate, *a, **k)
        with mock.patch.object(apply_mod.state_mod, "update_under_lock", side_effect=flaky):
            report = self._apply(self._plan(skip_memory=True), sync_memory=False)
        self.assertTrue((self.hA / "s1.jsonl").exists())             # 清除失敗不擋 session 寫入
        self.assertTrue(report.reconcile_failed)                     # 但要讓 CLI 非零
        self.assertTrue(any("清除既有 memory 基線失敗" in w for w in report.warnings))

    def test_g7_no_state_write_when_nothing_to_drop(self):
        state_mod.update_under_lock(lambda s: (s.known_memory.clear(), s.local_memory.clear()), self.state)
        with mock.patch.object(apply_mod, "_drop_memory_baselines",
                               wraps=apply_mod._drop_memory_baselines) as drop, \
                mock.patch.object(apply_mod.state_mod, "update_under_lock",
                                  wraps=apply_mod.state_mod.update_under_lock) as upd:
            self._apply(self._plan(skip_memory=True), sync_memory=False)
        drop.assert_called_once()
        self.assertFalse(any(c.args and c.args[0].__name__ == "_clear" for c in upd.call_args_list))

    def _skip_branch_memory_outcomes(self, module, attr):
        """plan 以 memory 開著算（含 memory 項），apply 時讓專案落進某條「整個專案略過」的分支。
        回 (開著時的 memory outcomes, config 關著時的 memory outcomes)。"""
        plan = self._plan(skip_memory=False)
        with mock.patch.object(module, attr, return_value=False):
            on = self._apply(plan, sync_memory=True)
            off = self._apply(plan, sync_memory=False)
        return ([o for o in on.outcomes if o.kind == "memory"], [o for o in off.outcomes if o.kind == "memory"])

    def test_g2_unsafe_branch_reports_no_memory_when_off(self):
        on, off = self._skip_branch_memory_outcomes(scan, "_safe_project_dir")
        self.assertEqual({o.result for o in on}, {"blocked-unsafe"})     # 對照：開著時這條分支會回報 memory
        self.assertEqual(off, [])

    def test_g2_uninitialized_branch_reports_no_memory_when_off(self):
        on, off = self._skip_branch_memory_outcomes(tombstone, "is_initialized")
        self.assertEqual({o.result for o in on}, {"blocked-uninitialized"})
        self.assertEqual(off, [])

    def test_g2_unreadable_branch_reports_no_memory_when_off(self):
        on, off = self._skip_branch_memory_outcomes(scan, "_dir_scannable")
        self.assertEqual({o.result for o in on}, {"skipped-unreadable"})
        self.assertEqual(off, [])

    def test_g2_plan_flag_off_overrides_config_on(self):
        # plan 標 memory_disabled、config 卻開著 → 不呼叫 `_apply_project_memory`（它在 memories 為空時
        # 仍會 reconcile local_memory 基線、重建索引）。
        with mock.patch.object(apply_mod, "_apply_project_memory",
                               side_effect=AssertionError("不該處理 memory")):
            self._apply(self._plan(skip_memory=True), sync_memory=True)

    def test_control_memory_applied_when_on(self):
        # 對照組：都開著時同一份資料確實會寫 memory。
        self._apply(self._plan(skip_memory=False), sync_memory=True)
        self.assertTrue((self.hA / "memory" / "loc.md").exists())
        self.assertTrue((self.lA / "memory" / "hub.md").exists())


class TestMemoryBaselineOnlyFromBootstrap(_Harness, unittest.TestCase):
    """memory 基線只由 bootstrap 建立：apply 的逐檔提交不從無到有建（G8）。預設路徑（`sync_memory` 開著）同樣適用。"""

    def setUp(self):
        super().setUp()
        # 本機沒對 projA 建過 memory 基線（例如 hub 的 coverage 來自別台的 bootstrap）；session 基線照舊。
        state_mod.update_under_lock(lambda s: (s.known_memory.clear(), s.local_memory.clear()), self.state)
        for d in (self.lA, self.hA):
            (d / "memory" / "common.md").write_text(_mem("common"), encoding="utf-8")

    def test_identical_does_not_create_baseline(self):
        for _ in range(2):
            report = self._apply(self._plan(skip_memory=False), sync_memory=True)
            self.assertEqual(self._mem_action(report, "common.md"), "identical")
            self.assertEqual(self._mem_action(report, "loc.md"), "blocked-no-baseline")
        self.assertFalse((self.hA / "memory" / "loc.md").exists())
        self.assertFalse((self.lA / "memory" / "hub.md").exists())
        self.assertNotIn("projA", self._st().known_memory)

    def test_commit_memory_require_baseline(self):
        state_mod.commit_memory("projA", "common.md", self.state, require_baseline=True)
        self.assertNotIn("projA", self._st().known_memory)                       # 沒有基線 → 不建
        state_mod.commit_memory("projA", "common.md", self.state)                # 不要求 → 照舊建
        state_mod.commit_memory("projA", "other.md", self.state, require_baseline=True)
        self.assertEqual(self._st().known_memory["projA"], {"common.md", "other.md"})  # 有基線 → 照常加

    def test_control_bootstrapped_identical_is_recorded(self):
        # 對照組：有基線時 identical 照常記進 known_memory（證明上面不是因為 identical 本來就不記）。
        state_mod.update_under_lock(lambda s: (s.known_memory.setdefault("projA", set()),
                                               s.local_memory.setdefault("projA", set())), self.state)
        self._apply(self._plan(skip_memory=False), sync_memory=True)
        self.assertIn("common.md", self._st().known_memory["projA"])


class TestBootstrapSkipMemory(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.local, self.hub = self.tmp / "local", self.tmp / "hub"
        self.lA = self.local / "projA"
        (self.lA / "memory").mkdir(parents=True)
        self.hub.mkdir()
        fx.write_jsonl(fx.linear(), str(self.lA / "s1.jsonl"))
        (self.lA / "memory" / "fact.md").write_text(_mem("fact"), encoding="utf-8")
        self.state_path = self.tmp / "state.json"

    def tearDown(self):
        self._td.cleanup()

    def _scan(self, *, skip_memory, **kw):
        return bootstrap.scan_baseline(self.local, self.hub, None, identity_fn=_name_match,
                                       mappings={"projA": "projA"}, skip_memory=skip_memory, **kw)

    def test_g3_memory_never_read(self):
        with mock.patch.object(bootstrap, "_mem_names", side_effect=AssertionError("不該讀 memory")):
            plan = self._scan(skip_memory=True)
        self.assertTrue(plan.memory_disabled)
        p = plan.mapped[0]
        self.assertEqual((p.mem_both, p.mem_local_only, p.mem_hub_only), ([], [], []))

    def test_g3_restore_branch_memory_never_read(self):
        # `--map` 指到 local 還沒有的夾（從 hub 還原）走另一條掃描路徑，同樣不讀 memory。
        hR = self.hub / "projR"
        (hR / "memory").mkdir(parents=True)
        (hR / "memory" / "r.md").write_text(_mem("r"), encoding="utf-8")
        fx.write_jsonl(fx.linear(), str(hR / "s9.jsonl"))
        maps = {"projA": "projA", "projR": "projR"}

        def scan_r(skip):
            plan = bootstrap.scan_baseline(self.local, self.hub, None, identity_fn=_name_match,
                                           mappings=maps, skip_memory=skip)
            return next(p for p in plan.projects if p.project_key == "projR")
        on = scan_r(False)
        self.assertTrue(on.create_local)
        self.assertEqual(on.mem_hub_only, ["r.md"])                     # 對照：開著時這條路徑確實會掃 memory
        with mock.patch.object(bootstrap, "_mem_names", side_effect=AssertionError("不該讀 memory")):
            self.assertEqual(scan_r(True).mem_hub_only, [])

    def test_g4_apply_not_aborted_by_local_memory(self):
        # local 有 memory 檔；預覽沒掃 memory。落地前的重新比對若照樣比 memory，就會誤判「已變」而中止。
        bootstrap.apply_baseline(self._scan(skip_memory=True), self.hub, self.state_path)
        st = state_mod.load_or_none(self.state_path)
        self.assertEqual(st.local_sessions["projA"], {"s1"})

    def test_g5_all_memory_baselines_cleared(self):
        # 這次 bless 的 projA 與沒有 bless 的 projB 都清掉（不變量：關閉時 state 裡沒有任何 memory 基線）。
        state_mod.save(State(known_memory={"projA": {"old.md"}, "projB": {"b.md"}},
                             local_memory={"projA": {"old.md"}, "projB": {"b.md"}}), self.state_path)
        bootstrap.apply_baseline(self._scan(skip_memory=True), self.hub, self.state_path)
        st = state_mod.load_or_none(self.state_path)
        self.assertEqual((st.known_memory, st.local_memory), ({}, {}))
        self.assertIn("projA", st.known_sessions)

    def test_ignore_memory_name_writes_no_tombstone(self):
        plan = self._scan(skip_memory=True, ignore={"fact.md"})
        summary = bootstrap.apply_baseline(plan, self.hub, self.state_path)
        self.assertEqual(summary["mem_tombstoned"], [])
        self.assertEqual(list((self.hub / "projA" / tombstone.TOMB_DIR).glob("memory-*")), [])

    def test_memory_disabled_plan_writes_no_memory_tombstone_even_if_ignore_listed(self):
        # 不一致的 plan（以 memory 開著掃出要忽略的 memory，卻標 memory_disabled）落地時也不寫 memory 墓碑：
        # 寫墓碑那一步自己要看 memory_disabled，不能只靠掃描時集合為空。
        plan = self._scan(skip_memory=False, ignore={"fact.md"})
        self.assertEqual(plan.mapped[0].mem_ignored, ["fact.md"])       # 對照：開著掃確實會寫這則的墓碑
        plan.memory_disabled = True
        summary = bootstrap.apply_baseline(plan, self.hub, self.state_path)
        self.assertEqual(summary["mem_tombstoned"], [])
        self.assertEqual(list((self.hub / "projA" / tombstone.TOMB_DIR).glob("memory-*")), [])

    def test_control_memory_baseline_when_on(self):
        bootstrap.apply_baseline(self._scan(skip_memory=False), self.hub, self.state_path)
        self.assertEqual(state_mod.load_or_none(self.state_path).local_memory["projA"], {"fact.md"})

    def test_reenable_without_rebootstrap_is_fail_closed(self):
        # 關閉時 bootstrap → 之後打開 memory 同步但沒重跑 bootstrap → memory 無基線 → 不自動套用、不複製。
        bootstrap.apply_baseline(self._scan(skip_memory=True), self.hub, self.state_path)
        st = state_mod.load_or_none(self.state_path)
        plan = scan.build_plan(self.local, self.hub, st, identity_fn=_name_match)
        pp = next(p for p in plan.projects if p.hub_dir == str(self.hub / "projA"))
        self.assertEqual([m.action for m in pp.memories], ["blocked-no-baseline"])
        apply_mod.apply_plan(plan, local_root=self.local, hub_root=self.hub,
                             config=Config(own_hub=str(self.hub)), state=st,
                             state_path=str(self.state_path))
        self.assertFalse((self.hub / "projA" / "memory" / "fact.md").exists())

    def test_format_baseline_notice_and_no_memory_lines(self):
        out = bootstrap.format_baseline(self._scan(skip_memory=True))
        self.assertIn("memory 同步已關閉", out)
        self.assertNotIn("記憶：", out)


class TestCliSkipMemory(_Harness, unittest.TestCase):
    def _run(self, argv, cfg):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli.config_mod, "load", return_value=cfg), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*argv, "--hub", str(self.hub), "--local-root", str(self.local),
                             "--state", str(self.state)])
        return code, out.getvalue(), err.getvalue()

    def test_g6_nudge_silent(self):
        # 對照：開著時同一份資料會 nudge（hub-only/local-only memory 待同步）。
        code, out, _ = self._run(["nudge", "--text"], Config())
        self.assertEqual(code, 0)
        self.assertIn("記憶", out)
        code, out, err = self._run(["nudge", "--text"], Config(sync_memory=False))
        self.assertEqual((code, out, err), (0, "", ""))

    def test_status_notice_and_no_memory_items(self):
        code, out, _ = self._run(["status"], Config(sync_memory=False))
        self.assertEqual(code, 0)
        self.assertIn("memory 同步已關閉", out)
        self.assertNotIn("loc.md", out)
        self.assertNotIn("hub.md", out)

    def test_sync_apply_end_to_end(self):
        before_l, before_h = _tree(self.lA / "memory"), _tree(self.hA / "memory")
        code, _, _ = self._run(["sync", "--apply"], Config(sync_memory=False))
        self.assertEqual(code, 0)
        self.assertTrue((self.hA / "s1.jsonl").exists())
        self.assertEqual(_tree(self.lA / "memory"), before_l)
        self.assertEqual(_tree(self.hA / "memory"), before_h)

    def test_bootstrap_warns_on_memory_ignore(self):
        _, _, err = self._run(["bootstrap", "--ignore", "loc.md"], Config(sync_memory=False))
        self.assertIn("memory 同步已關閉", err)
        self.assertIn("loc.md", err)

    def test_sync_apply_post_apply_plan_skips_memory(self):
        # apply 之後為報告重算的那份 plan 也不讀 memory（不只 apply 之前那一份）。
        with mock.patch.object(scan, "_plan_memories", side_effect=AssertionError("不該讀 memory")):
            code, _, _ = self._run(["sync", "--apply"], Config(sync_memory=False))
        self.assertEqual(code, 0)
        self.assertTrue((self.hA / "s1.jsonl").exists())

    def test_bootstrap_scan_skips_memory(self):
        with mock.patch.object(bootstrap, "_mem_names", side_effect=AssertionError("不該讀 memory")):
            code, out, _ = self._run(["bootstrap", "--map", "projA=projA"], Config(sync_memory=False))
        self.assertEqual(code, 0)
        self.assertIn("memory 同步已關閉", out)

    STALE = "還留著關閉前的 memory 基線"

    def test_g9_status_warns_on_stale_baselines_and_writes_nothing(self):
        before = self.state.read_bytes()
        code, _, err = self._run(["status"], Config(sync_memory=False))
        self.assertEqual(code, 0)
        self.assertIn(self.STALE + "（1 個專案）", err)                  # 空集也算基線
        self.assertEqual(self.state.read_bytes(), before)               # 唯讀：不清基線、不寫 state

    def test_g9_sync_preview_and_bootstrap_preview_warn(self):
        before = self.state.read_bytes()
        _, _, err = self._run(["sync"], Config(sync_memory=False))
        self.assertIn(self.STALE, err)
        _, _, err = self._run(["bootstrap", "--map", "projA=projA"], Config(sync_memory=False))
        self.assertIn(self.STALE, err)
        self.assertEqual(self.state.read_bytes(), before)

    def test_g9_no_warning_when_apply_clears_or_memory_on(self):
        _, _, err = self._run(["sync", "--apply"], Config(sync_memory=False))   # apply 會清，不警告
        self.assertNotIn(self.STALE, err)
        _, _, err = self._run(["status"], Config(sync_memory=False))           # 已清掉 → 不再警告
        self.assertNotIn(self.STALE, err)
        state_mod.update_under_lock(lambda s: s.known_memory.setdefault("projA", set()), self.state)
        _, _, err = self._run(["status"], Config())                             # 開著時基線是正常的
        self.assertNotIn(self.STALE, err)

    def test_drop_failure_makes_sync_apply_exit_nonzero(self):
        real = apply_mod.state_mod.update_under_lock

        def flaky(mutate, *a, **k):
            if getattr(mutate, "__name__", "") == "_clear":
                raise OSError("locked")
            return real(mutate, *a, **k)
        with mock.patch.object(apply_mod.state_mod, "update_under_lock", side_effect=flaky):
            code, out, _ = self._run(["sync", "--apply"], Config(sync_memory=False))
        self.assertEqual(code, 1)
        self.assertTrue((self.hA / "s1.jsonl").exists())                # 清除失敗不擋 session 寫入
        self.assertIn("清除既有 memory 基線失敗", out)


if __name__ == "__main__":
    unittest.main()
