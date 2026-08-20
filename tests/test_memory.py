"""Block 1（memory 唯讀核心）測試：frontmatter 解析、正規化內容 hash、identity、列舉、三態。"""
import os
import shutil
import tempfile
import unicodedata
import unittest
from pathlib import Path

from claude_session_sync import atomicio, memory
from claude_session_sync.canonical import FileState

FM = """---
name: review-methodology
description: "loop + cross-model"
metadata:
  type: feedback
  node_type: memory
---

正文第一段。

正文第二段。
"""


def _doc(text: str) -> memory.MemoryDoc:
    return memory.load_memory_bytes(text.encode("utf-8"))


class TestFrontmatterParse(unittest.TestCase):
    def test_happy_path(self):
        d = _doc(FM)
        self.assertEqual(d.state, FileState.OK)
        self.assertTrue(d.fm_ok)
        self.assertEqual(d.name, "review-methodology")
        self.assertEqual(d.frontmatter["description"], "loop + cross-model")
        self.assertEqual(d.frontmatter["metadata"], {"type": "feedback", "node_type": "memory"})
        self.assertEqual(d.body, "\n正文第一段。\n\n正文第二段。")  # 前導空行保留（不去除，codex gate）

    def test_no_frontmatter_falls_back(self):
        d = _doc("沒有 frontmatter 的純文字\n第二行\n")
        self.assertEqual(d.state, FileState.OK)
        self.assertFalse(d.fm_ok)
        self.assertIsNone(d.frontmatter)
        self.assertIsNone(d.name)

    def test_unterminated_fence_is_not_frontmatter(self):
        # 開了 --- 但沒收尾 → 不認 frontmatter，fail-closed 退整檔 raw。
        d = _doc("---\nname: x\n沒有收尾圍欄\n")
        self.assertFalse(d.fm_ok)

    def test_list_in_frontmatter_outside_subset(self):
        # 清單 `- x` 超出子集 → 完整解析失敗（fm_ok False、content_hash 退 raw）→ 身分**不可判 None**：
        # identity 只由 fm_ok 完整 parse 取得（唯完整 parse 保證頂層 name 唯一，codex gate4）；非子集 frontmatter
        # 跨檔身分留 P2（A14/A17.5）。
        d = _doc("---\nname: x\ntags:\n  - a\n  - b\n---\nbody\n")
        self.assertFalse(d.fm_ok)
        self.assertIsNone(d.name)

    def test_tab_indent_outside_subset(self):
        d = _doc("---\nmeta:\n\ttype: x\n---\nbody\n")
        self.assertFalse(d.fm_ok)

    def test_orphan_indent_outside_subset(self):
        # 縮排行卻無空值父鍵 → 子集外。
        d = _doc("---\nname: x\n  type: y\n---\nbody\n")
        self.assertFalse(d.fm_ok)

    def test_quotes_stripped(self):
        d = _doc("---\nname: 'quoted'\ndescription: \"dq\"\n---\nb\n")
        self.assertEqual(d.frontmatter["name"], "quoted")
        self.assertEqual(d.frontmatter["description"], "dq")

    def test_colon_no_space_in_value_preserved(self):
        # colon 後**非空白**（如 URL）仍是合法 plain scalar → 保留。
        d = _doc("---\nname: x\nurl: http://example.com\n---\nb\n")
        self.assertTrue(d.fm_ok)
        self.assertEqual(d.frontmatter["url"], "http://example.com")

    def test_colon_space_in_value_fail_closed(self):
        # `foo: bar`（colon+space）非安全 plain scalar（YAML mapping 分隔）→ fail-closed（codex gate）。
        a = _doc("---\nname: x\ndesc: foo: bar\n---\nb\n")
        q = _doc("---\nname: x\ndesc: \"foo: bar\"\n---\nb\n")
        self.assertFalse(a.fm_ok)
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(q))


class TestContentHash(unittest.TestCase):
    def test_key_order_invariant(self):
        a = _doc("---\nname: x\nmetadata:\n  a: p\n  b: q\n---\nbody\n")
        b = _doc("---\nname: x\nmetadata:\n  b: q\n  a: p\n---\nbody\n")
        self.assertTrue(a.fm_ok and b.fm_ok)
        self.assertEqual(memory.content_hash(a), memory.content_hash(b))

    def test_volatile_origin_session_excluded(self):
        # 只差 originSessionId（per-session provenance）→ 不應判成衝突。
        a = _doc("---\nname: x\nmetadata:\n  type: t\n  originSessionId: AAA\n---\nbody\n")
        b = _doc("---\nname: x\nmetadata:\n  type: t\n  originSessionId: BBB\n---\nbody\n")
        self.assertEqual(memory.content_hash(a), memory.content_hash(b))

    def test_top_level_volatile_excluded(self):
        a = _doc("---\nname: x\noriginSessionId: AAA\n---\nbody\n")
        b = _doc("---\nname: x\noriginSessionId: BBB\n---\nbody\n")
        self.assertEqual(memory.content_hash(a), memory.content_hash(b))

    def test_body_single_final_newline_invariant(self):
        # 只吸收**單一** POSIX 檔尾 newline（body\n == body）。
        a = _doc("---\nname: x\n---\nbody line\n")
        c = _doc("---\nname: x\n---\nbody line")
        self.assertEqual(memory.content_hash(a), memory.content_hash(c))

    def test_eof_blank_lines_preserved(self):
        # 多個檔尾空行不壓（unclosed code fence 內的尾端空白行是內容，codex gate2）。
        a = _doc("---\nname: x\n---\nbody line\n")
        b = _doc("---\nname: x\n---\nbody line\n\n\n")
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(b))

    def test_hard_break_trailing_spaces_preserved(self):
        # Markdown hard break（行尾兩空格）有語意 → 不得被吃掉 → 不同 hash（codex gate critical）。
        hard = _doc("---\nname: x\n---\nline  \nnext\n")
        soft = _doc("---\nname: x\n---\nline\nnext\n")
        self.assertNotEqual(memory.content_hash(hard), memory.content_hash(soft))

    def test_leading_blank_line_in_body_preserved(self):
        # 前導空行不去除（可能有語意）→ 安全方向（假衝突勝過靜默丟）。
        a = _doc("---\nname: x\n---\n\nbody\n")
        b = _doc("---\nname: x\n---\nbody\n")
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(b))

    def test_crlf_invariant(self):
        a = memory.load_memory_bytes("---\nname: x\n---\nbody\n".encode("utf-8"))
        b = memory.load_memory_bytes("---\r\nname: x\r\n---\r\nbody\r\n".encode("utf-8"))
        self.assertEqual(memory.content_hash(a), memory.content_hash(b))

    def test_quote_cosmetic_invariant(self):
        a = _doc("---\nname: x\ndescription: hi\n---\nb\n")
        b = _doc("---\nname: x\ndescription: \"hi\"\n---\nb\n")
        self.assertEqual(memory.content_hash(a), memory.content_hash(b))

    def test_body_difference_detected(self):
        a = _doc("---\nname: x\n---\nbody A\n")
        b = _doc("---\nname: x\n---\nbody B\n")
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(b))

    def test_frontmatter_value_difference_detected(self):
        a = _doc("---\nname: x\ndescription: A\n---\nb\n")
        b = _doc("---\nname: x\ndescription: B\n---\nb\n")
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(b))

    def test_nfc_invariant(self):
        nfd = unicodedata.normalize("NFD", "café")
        nfc = unicodedata.normalize("NFC", "café")
        self.assertNotEqual(nfd, nfc)
        a = _doc(f"---\nname: x\n---\n{nfd}\n")
        b = _doc(f"---\nname: x\n---\n{nfc}\n")
        self.assertEqual(memory.content_hash(a), memory.content_hash(b))

    def test_raw_fallback_distinguishes(self):
        # fail-closed raw 路徑仍須區分內容、又吸收 CRLF 與單一檔尾 newline（多個尾端空行不吸收，gate2）。
        a = _doc("沒 frontmatter A\n")
        b = _doc("沒 frontmatter B\n")
        c = _doc("沒 frontmatter A\r\n")  # 與 a 僅 CRLF 差異
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(b))
        self.assertEqual(memory.content_hash(a), memory.content_hash(c))


class TestThreeState(unittest.TestCase):
    def test_zero_byte_damaged(self):
        d = memory.load_memory_bytes(b"")
        self.assertEqual(d.state, FileState.ZERO_BYTE)
        self.assertTrue(d.state.is_damaged)
        self.assertIsNone(memory.content_hash(d))

    def test_blank_damaged(self):
        d = memory.load_memory_bytes(b"  \n\t\n")
        self.assertEqual(d.state, FileState.BLANK)
        self.assertIsNone(memory.content_hash(d))

    def test_decode_error_not_crash(self):
        d = memory.load_memory_bytes(b"\xc3\x28 not utf8")
        self.assertEqual(d.state, FileState.DECODE_ERROR)
        self.assertIsNotNone(d.decode_error)
        self.assertIsNone(memory.content_hash(d))

    def test_utf16_bom_recovers(self):
        d = memory.load_memory_bytes(FM.encode("utf-16"))  # 含 BOM
        self.assertEqual(d.state, FileState.OK)
        self.assertTrue(d.fm_ok)
        self.assertEqual(d.name, "review-methodology")


class TestListing(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_excludes_index_dotfiles_subdirs(self):
        (self.tmp / "a.md").write_text("---\nname: a\n---\nx\n", encoding="utf-8")
        (self.tmp / "b.md").write_text("---\nname: b\n---\ny\n", encoding="utf-8")
        (self.tmp / "MEMORY.md").write_text("# index\n", encoding="utf-8")
        (self.tmp / ".hidden.md").write_text("hidden\n", encoding="utf-8")
        (self.tmp / ".merge").mkdir()
        (self.tmp / ".merge" / "c.md").write_text("inner\n", encoding="utf-8")
        (self.tmp / "notes.txt").write_text("not md\n", encoding="utf-8")
        files = memory.list_memory_files(self.tmp)
        self.assertEqual(set(files), {"a.md", "b.md"})

    def test_missing_dir(self):
        self.assertEqual(memory.list_memory_files(self.tmp / "nope"), {})

    def test_uppercase_ext_and_index_casefold(self):
        # 跨 OS（codex r1-6）：大寫副檔名應視為 memory；大寫 MEMORY.MD 仍須排除。
        (self.tmp / "up.MD").write_text("---\nname: up\n---\nx\n", encoding="utf-8")
        (self.tmp / "MEMORY.MD").write_text("# idx\n", encoding="utf-8")
        files = memory.list_memory_files(self.tmp)
        self.assertIn("up.MD", files)
        self.assertNotIn("MEMORY.MD", files)


class TestFailClosedHardening(unittest.TestCase):
    """codex R1 修正回歸：語意不同不得壓成同 hash；超出子集一律 fail-closed 退 raw。"""

    def test_bool_value_fail_closed(self):
        # flag: true（YAML bool）不得與 flag: "true"（string）壓成同 hash。
        t = _doc("---\nname: x\nflag: true\n---\nb\n")
        s = _doc("---\nname: x\nflag: \"true\"\n---\nb\n")
        self.assertFalse(t.fm_ok)   # bool token → fail-closed 退 raw
        self.assertTrue(s.fm_ok)
        self.assertNotEqual(memory.content_hash(t), memory.content_hash(s))

    def test_number_value_fail_closed(self):
        n = _doc("---\nname: x\nver: 1\n---\nb\n")
        q = _doc("---\nname: x\nver: \"1\"\n---\nb\n")
        self.assertFalse(n.fm_ok)
        self.assertNotEqual(memory.content_hash(n), memory.content_hash(q))

    def test_flow_list_fail_closed(self):
        lst = _doc("---\nname: x\ntags: [a, b]\n---\nb\n")
        s = _doc("---\nname: x\ntags: \"[a, b]\"\n---\nb\n")
        self.assertFalse(lst.fm_ok)
        self.assertNotEqual(memory.content_hash(lst), memory.content_hash(s))

    def test_quoted_with_backslash_fail_closed(self):
        d = _doc('---\nname: x\ndesc: "a\\b"\n---\nbody\n')
        self.assertFalse(d.fm_ok)

    def test_quoted_with_inner_quote_fail_closed(self):
        d = _doc('---\nname: x\n' + 'desc: "a"b"' + '\n---\nbody\n')
        self.assertFalse(d.fm_ok)

    def test_duplicate_top_key_fail_closed(self):
        dup = _doc("---\nname: x\ndesc: A\ndesc: B\n---\nb\n")
        only = _doc("---\nname: x\ndesc: B\n---\nb\n")
        self.assertFalse(dup.fm_ok)   # 重複鍵 → 退 raw，不靜默丟 A
        self.assertNotEqual(memory.content_hash(dup), memory.content_hash(only))

    def test_duplicate_nested_key_fail_closed(self):
        # 用字串值（非數字），確保 fail-closed 是因「重複巢狀鍵」而非值型別（codex r2-4）。
        dup = _doc("---\nname: x\nmeta:\n  a: one\n  a: two\n---\nb\n")
        self.assertFalse(dup.fm_ok)

    def test_nested_string_non_dup_parses(self):
        # 正向對照：同路徑非重複的巢狀字串應可解析（證上面的 fail 來自重複檢查，非型別）。
        d = _doc("---\nname: x\nmeta:\n  a: one\n  b: two\n---\nbody\n")
        self.assertTrue(d.fm_ok)
        self.assertEqual(d.frontmatter["meta"], {"a": "one", "b": "two"})

    def test_deeper_indent_fail_closed(self):
        d = _doc("---\nname: x\nmeta:\n  sub: v\n    deep: y\n---\nb\n")
        self.assertFalse(d.fm_ok)

    def test_four_space_indent_fail_closed(self):
        d = _doc("---\nname: x\nmeta:\n    sub: v\n---\nb\n")
        self.assertFalse(d.fm_ok)

    def test_one_space_indent_fail_closed(self):
        d = _doc("---\nname: x\nmeta:\n sub: v\n---\nb\n")
        self.assertFalse(d.fm_ok)

    def test_name_slug_identity_exact_or_none(self):
        # identity = name slug，回原值不改（exact，含 `-_.`）；非 slug 形（含空白/引號等）→ None（不可判），
        # **不**靜默 strip 成 "x"（靜默 strip 會把語意不同者壓同身分）。slug 限制是 gate2 防誤抽的安全閥。
        self.assertEqual(_doc("---\nname: x-y_z.1\n---\nb\n").name, "x-y_z.1")  # slug 原樣
        self.assertIsNone(_doc('---\nname: " x "\n---\nb\n').name)             # 含空白 → 非 slug → None

    def test_plain_string_quote_still_collapses(self):
        # 純字串的引號差異仍須吸收（只有「型別會變」者才 fail-closed）。
        a = _doc("---\nname: x\ndesc: hello\n---\nb\n")
        b = _doc("---\nname: x\ndesc: \"hello\"\n---\nb\n")
        self.assertTrue(a.fm_ok and b.fm_ok)
        self.assertEqual(memory.content_hash(a), memory.content_hash(b))


class TestBomBlank(unittest.TestCase):
    """codex r1-5：BOM 須在 blank 判斷前移除，否則 BOM-only/BOM+空白被誤判 OK。"""

    def test_utf16_bom_only_is_blank(self):
        d = memory.load_memory_bytes("".encode("utf-16"))   # 只有 BOM
        self.assertEqual(d.state, FileState.BLANK)
        self.assertIsNone(memory.content_hash(d))

    def test_utf16_bom_plus_whitespace_is_blank(self):
        d = memory.load_memory_bytes("  \n".encode("utf-16"))
        self.assertEqual(d.state, FileState.BLANK)


class TestR2Hardening(unittest.TestCase):
    """codex R2（resume）修正回歸：key 子集 allowlist、完整 YAML 隱式型別、單一 BOM。"""

    def test_list_of_mapping_key_fail_closed(self):
        # `- a: p` 的 key 是 "- a"（list marker），不得被當 mapping key（反序 list 經 canon 排序後同 hash）。
        d = _doc("---\nname: x\n- a: p\n- b: q\n---\nbody\n")
        self.assertFalse(d.fm_ok)

    def test_inline_comment_fail_closed(self):
        a = _doc("---\nname: x\ndesc: foo # c\n---\nb\n")
        q = _doc("---\nname: x\ndesc: \"foo # c\"\n---\nb\n")
        self.assertFalse(a.fm_ok)   # YAML 把 # c 當註解 → 與 quoted 不同義 → fail-closed
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(q))

    def test_timestamp_fail_closed(self):
        d = _doc("---\nname: x\ndate: 2024-06-20\n---\nb\n")
        q = _doc("---\nname: x\ndate: \"2024-06-20\"\n---\nb\n")
        self.assertFalse(d.fm_ok)
        self.assertNotEqual(memory.content_hash(d), memory.content_hash(q))

    def test_sexagesimal_fail_closed(self):
        d = _doc("---\nname: x\ndur: 1:20\n---\nb\n")
        self.assertFalse(d.fm_ok)

    def test_yes_no_y_n_bool_fail_closed(self):
        for tok in ("yes", "no", "on", "off", "y", "n", "Yes", "TRUE"):
            d = _doc(f"---\nname: x\nf: {tok}\n---\nb\n")
            self.assertFalse(d.fm_ok, f"{tok} 應 fail-closed")

    def test_e_notation_number_fail_closed(self):
        d = _doc("---\nname: x\nv: 1e3\n---\nb\n")
        q = _doc("---\nname: x\nv: \"1e3\"\n---\nb\n")
        self.assertFalse(d.fm_ok)
        self.assertNotEqual(memory.content_hash(d), memory.content_hash(q))

    def test_slug_and_uuid_still_parse(self):
        # 真實 memory 值（kebab slug、UUID）不得被新嚴格規則誤殺。
        d = _doc("---\nname: review-methodology\nmetadata:\n"
                 "  originSessionId: 9d2447dc-afdb-466a-bb8f-68f4b9f6f7ce\n---\nbody\n")
        self.assertTrue(d.fm_ok)
        self.assertEqual(d.name, "review-methodology")

    def test_colon_lead_value_fail_closed(self):
        # `desc: : foo` → 值 ": foo"（leading `:` indicator）不得被當純字串、與 quoted 同 hash（codex r3）。
        a = _doc("---\nname: x\ndesc: : foo\n---\nb\n")
        q = _doc("---\nname: x\ndesc: \": foo\"\n---\nb\n")
        self.assertFalse(a.fm_ok)
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(q))

    def test_double_bom_preserves_content(self):
        # 只剝一個 codec BOM；內容自帶的第二個 ﻿ 不得靜默丟（utf-8-sig 已消耗第一個）。
        one = memory.load_memory_bytes("﻿body".encode("utf-8"))
        two = memory.load_memory_bytes("﻿﻿body".encode("utf-8"))
        self.assertNotEqual(memory.content_hash(one), memory.content_hash(two))


class TestGateHardening(unittest.TestCase):
    """codex 塊末 fresh gate 修正回歸：圍欄縮排、空 mapping、型別折疊 key、symlink、非目錄。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_indented_fence_not_frontmatter(self):
        # `  ---`（縮排）不是圍欄 → 不得與真 frontmatter 同 hash。
        a = _doc("  ---\nname: x\n  ---\nbody\n")
        b = _doc("---\nname: x\n---\nbody\n")
        self.assertFalse(a.fm_ok)
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(b))

    def test_empty_mapping_vs_only_volatile_child(self):
        # `meta:` 無 child（null/空 map 歧義）→ fail-closed；尤其不得與「只有 volatile child」剔除後同 hash。
        empty = _doc("---\nname: x\nmeta:\n---\nbody\n")
        only_vol = _doc("---\nname: x\nmeta:\n  originSessionId: A\n---\nbody\n")
        self.assertFalse(empty.fm_ok)
        self.assertTrue(only_vol.fm_ok)
        self.assertNotEqual(memory.content_hash(empty), memory.content_hash(only_vol))

    def test_empty_mapping_mid_block_fail_closed(self):
        # 空 `key:` 在中段（後接另一頂層鍵）也須 fail-closed。
        d = _doc("---\nname: x\nmeta:\nother: y\n---\nbody\n")
        self.assertFalse(d.fm_ok)

    def test_nbsp_after_fence_not_fence(self):
        # `---` 後接 NBSP（U+00A0）不是圍欄（只容忍 ASCII 空格）→ 不得與真 `---` 同 hash（codex gate2）。
        a = _doc("--- \nname: x\n---\nbody\n")
        b = _doc("---\nname: x\n---\nbody\n")
        self.assertFalse(a.fm_ok)
        self.assertNotEqual(memory.content_hash(a), memory.content_hash(b))

    def test_trailing_ascii_space_fence_ok(self):
        # 反向：`---` 後接 ASCII 空格仍是圍欄（cosmetic）→ 與 `---` 同 hash（\x20 強制 ASCII 空格）。
        a = _doc("---\x20\nname: x\n---\x20\nbody\n")
        b = _doc("---\nname: x\n---\nbody\n")
        self.assertTrue(a.fm_ok and b.fm_ok)
        self.assertEqual(memory.content_hash(a), memory.content_hash(b))

    def test_typed_key_fail_closed(self):
        # YAML 把 true/True 折成同一 bool key、1/01 折成 int → 反序經 canon 排序後同 hash → 須 fail-closed。
        d = _doc("---\nname: x\ntrue: A\nTrue: B\n---\nbody\n")
        self.assertFalse(d.fm_ok)
        n = _doc("---\nname: x\n1: A\n---\nbody\n")
        self.assertFalse(n.fm_ok)

    def test_symlink_excluded(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        memdir = self.tmp / "mem"
        memdir.mkdir()
        (memdir / "real.md").write_text("---\nname: r\n---\nx\n", encoding="utf-8")
        try:
            (memdir / "link.md").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink 不可用")
        files = memory.list_memory_files(memdir)
        self.assertIn("real.md", files)
        self.assertNotIn("link.md", files)

    def test_non_dir_returns_empty(self):
        f = self.tmp / "notadir"
        f.write_text("x\n", encoding="utf-8")
        self.assertEqual(memory.list_memory_files(f), {})


class TestIdentityExtraction(unittest.TestCase):
    """identity（`.name` slug）抽取——與完整子集解析解耦（gate2）但結構安全（gate3）。最高不變量：永不把
    多行構造內的 `name:` 誤當頂層身分（conflation/mis-suppress），也不因出子集欄漏掉乾淨命名（漏判重複/漏擋復活）。"""

    def test_fm_ok_name_extracted_any_position(self):
        # fm_ok 用 strict parse（懂結構）→ name 不論位置都取得（即使在巢狀區塊之後）。
        self.assertEqual(_doc("---\nname: my-fact\n---\nb\n").name, "my-fact")
        self.assertEqual(_doc("---\nmetadata:\n  type: project\nname: my-fact\n---\nb\n").name, "my-fact")

    def test_out_of_subset_identity_is_none(self):
        # 出子集值若**可能吃掉後續行**（flow `[`/`{`、區塊純量 `|`/`>`、未閉合引號）→ 身分仍一律 None：
        # 那時「後面那些 col-0 的 key: value 是不是頂層」不再成立 → 頂層 name 唯一性失守（codex gate4）。
        # ⚠ 2026-08-19 起這**不再**等於「非 fm_ok 就 None」——只折疊型別的值（如 `modified:` 時間戳）現在
        # 解得出身分（見 TestIdentityLenientScan）。content_hash 不受影響、仍走 raw fallback。
        self.assertIsNone(_doc("---\nname: my-fact\ntags: [a, b]\n---\nb\n").name)
        self.assertIsNone(_doc("---\ndesc-x: plain\nname: my-fact\ntags: [a, b]\n---\nb\n").name)

    def test_bad_name_line_is_none(self):
        # name 行本身不可判（list 值 / 非 slug / 缺）→ None（不可判，fail-closed）。
        self.assertIsNone(_doc("---\nname: [a, b]\ndesc: d\n---\nb\n").name)
        self.assertIsNone(_doc('---\nname: "a b"\ntags: [x]\n---\nb\n').name)   # 含空白 → 非 slug
        self.assertIsNone(_doc("---\ndesc: d\ntags: [x]\n---\nb\n").name)        # 無 name

    def test_multiline_flow_mapping_name_not_misread(self):
        # gate3/gate4：`metadata: {` 開多行 flow → 整段非 fm_ok → 身分 None（不論 flow 內有無 col-0 `name:`、
        # 也不論真頂層 name 在 flow 前後）→ 絕不誤抽 flow 內的 `name:`，亦不冒險回部分掃描值。
        self.assertIsNone(_doc("---\nmetadata: {\nname: fake\n}\n---\nb\n").name)
        self.assertIsNone(_doc("---\nname: real\nmetadata: {\nname: fake\n}\n---\nb\n").name)

    def test_multiline_quoted_scalar_name_not_misread(self):
        # gate3：多行雙引號 scalar 的續行 col-0 `name: fake` 不可被當頂層 → None（停在開引號的複雜值）。
        self.assertIsNone(_doc('---\ndesc: "line1\nname: fake"\n---\nb\n').name)

    def test_nested_name_not_misread(self):
        # 巢狀 `  name: fake`（在 metadata: 下）不是頂層身分；頂層 name: real 才是。
        self.assertEqual(_doc("---\nname: real\nmetadata:\n  name: fake\n---\nb\n").name, "real")

    def test_name_after_complex_value_fail_closed_when_not_fm_ok(self):
        # name 在**可能跨行**的值（flow `[`）之後 → 掃描在該值處放棄整段 → None（fail-closed；保守但安全）。
        # 對照組在 TestIdentityLenientScan.test_name_after_type_folding_value_still_found：只折疊型別的值
        # 不會吃掉後續行，name 在它後面照樣取得。
        self.assertIsNone(_doc("---\ntags: [a, b]\nname: my-fact\n---\nb\n").name)


class TestIdentityLenientScan(unittest.TestCase):
    """2026-08-19：身分解析與 content_hash 解耦的回歸守衛。

    起因（真實資料，非假想）：Claude Code 自己的 memory 寫入器會寫**不加引號的 ISO 時間戳**
    `modified: 2026-08-09T01:23:15.897Z` → `_YAML_TIMESTAMP` 命中 → strict parse 整段回 None → 身分不可判。
    身分不可判會令 `local_unreadable` / `memory_identity_undecidable` 把**整個專案**的 memory 刪除傳播與
    copy 全部擋死；而寫入器每更新一則 memory 就重新製造一個這種檔。本機 120 個真實檔實測：20 則不可判 → 3 則。

    **本類同時是 cardinal 不變量的守衛**：放寬只准發生在**身分**，content_hash 一格都不能鬆
    （`test_hash_still_fail_closed_*`）——型別折疊撞 hash ＝ 把語意不同的 memory 判成同一則。"""

    REAL_SHAPE = (
        "---\n"
        "name: claude-multiaccount-notes\n"
        "description: 權威筆記是本機檔案\n"
        "metadata:\n"
        "  type: reference\n"
        "modified: 2026-08-09T01:23:15.897Z\n"
        "originSessionId: 0f0f0f0f-0000-0000-0000-000000000000\n"
        "---\n"
        "正文\n"
    )

    def test_real_writer_timestamp_no_longer_blocks_identity(self):
        d = _doc(self.REAL_SHAPE)
        self.assertFalse(d.fm_ok)                                 # 仍出子集 → hash 照樣走 raw fallback
        self.assertEqual(d.name, "claude-multiaccount-notes")     # 但身分解得出來

    def test_hash_still_fail_closed_on_type_folding(self):
        # cardinal：`x: 2026-08-09` 與 `x: "2026-08-09"` 絕不可壓成同一 hash。
        bare = _doc('---\nname: x\nmodified: 2026-08-09\n---\nb\n')
        quoted = _doc('---\nname: x\nmodified: "2026-08-09"\n---\nb\n')
        self.assertFalse(bare.fm_ok)
        self.assertTrue(quoted.fm_ok)
        self.assertNotEqual(memory.content_hash(bare), memory.content_hash(quoted))
        self.assertEqual(bare.name, quoted.name)                  # 身分同、hash 不同 ＝ 正是要的解耦

    def test_hash_still_fail_closed_on_bool_and_number(self):
        for bare_v, q_v in (("true", '"true"'), ("1", '"1"')):
            with self.subTest(v=bare_v):
                a = _doc("---\nname: x\nflag: %s\n---\nb\n" % bare_v)
                b = _doc("---\nname: x\nflag: %s\n---\nb\n" % q_v)
                self.assertNotEqual(memory.content_hash(a), memory.content_hash(b))

    def test_duplicate_top_level_name_still_none(self):
        # 唯一性保證：重複頂層鍵 → 身分不可信 → None（與 strict parse 相同的 fail-closed）。
        self.assertIsNone(_doc("---\nname: a\nname: b\nmodified: 2026-08-09T01:00:00Z\n---\nb\n").name)
        self.assertIsNone(_doc("---\nname: a\ndesc: d\ndesc: e\n---\nb\n").name)

    def test_block_scalar_hiding_fake_name_still_none(self):
        """區塊純量會吃掉後續行 → 其中的 col-0 `name:` 不是頂層 → 整段放棄（絕不誤抽 fake）。

        ⚠ 反例**刻意不放**真的頂層 `name:`。原本寫成 `name: real / desc: | / name: fake`，
        守衛隔離矩陣（REVIEW.md §2.2）證明那是**假測試**——它其實是被「重複頂層鍵」那道守衛擋下的：
        把 `_identity_value` 的 `_UNSAFE_LEAD` 檢查整個拿掉，它照樣回 None。現在這個形狀拿掉守衛
        就會抽出 'fake'（實測），才真的在測 `_UNSAFE_LEAD`。"""
        for ind in ("|", ">", "|-", ">2"):
            with self.subTest(ind=ind):
                self.assertIsNone(_doc("---\ndesc: %s\nname: fake\n---\nb\n" % ind).name)
        # 另一半：真的有頂層 name 時也不可被區塊純量裡的假 name 蓋掉（此形狀由重複鍵守衛兜底）。
        self.assertIsNone(_doc("---\nname: real\ndesc: |\nname: fake\n---\nb\n").name)
        # ⚠ 上面那些反例的 `name: fake` **沒有縮排**，所以在真 YAML 裡它根本不在區塊純量內、而是另一個頂層鍵
        # （codex memid-r3 low：測試通過的 YAML 理由與註解宣稱的不符）。真正「藏在區塊純量裡」是這個形狀——
        # 縮排的 `name:` 是純量內容、不是頂層鍵，抽出 'fake' 就是把非頂層的值當成身分。
        self.assertIsNone(_doc("---\ndesc: |\n  name: fake\n---\nb\n").name)
        self.assertIsNone(_doc("---\nname: real\ndesc: |\n  name: fake\n---\nb\n").name)

    def test_unterminated_quote_still_none(self):
        self.assertIsNone(_doc('---\ndesc: "line1\nname: fake\n---\nb\n').name)

    def test_name_after_type_folding_value_still_found(self):
        # 對照 TestIdentityExtraction.test_name_after_complex_value_fail_closed_when_not_fm_ok：
        # 只折疊型別的值不會吃掉後續行 → name 在它**之後**照樣取得。
        d = _doc("---\nmodified: 2026-08-09T01:23:15.897Z\nname: my-fact\n---\nb\n")
        self.assertFalse(d.fm_ok)
        self.assertEqual(d.name, "my-fact")

    def test_colon_space_and_inline_comment_values_no_longer_block_identity(self):
        # 真實資料裡的另外兩種成因：description 值含 `: `、或含 ` #`。兩者都不跨行 → 身分可判、hash 仍退 raw。
        for val in ("跨模型迴圈: 筆記", "note # not-a-comment"):
            with self.subTest(val=val):
                d = _doc("---\nname: my-fact\ndesc: %s\n---\nb\n" % val)
                self.assertFalse(d.fm_ok)
                self.assertEqual(d.name, "my-fact")

    def test_quoted_value_with_backslash_no_longer_blocks_identity(self):
        # 真實資料的第四種成因（obts-dflow-dogfooding-ground.md）：quoted 值含反斜線 escape。
        d = _doc('---\nname: my-fact\ndesc: "a\\b"\n---\nb\n')
        self.assertFalse(d.fm_ok)
        self.assertEqual(d.name, "my-fact")

    def test_non_slug_name_still_none(self):
        # 第二個獨立成因（資料面，非解析器）：`name:` 寫成整句英文 → 非 slug → 仍不可判。
        d = _doc("---\nname: Distinguish handoff from worker spawn\nmodified: 2026-08-09T01:00:00Z\n---\nb\n")
        self.assertIsNone(d.name)

    def test_no_frontmatter_fence_still_none(self):
        self.assertIsNone(_doc("name: my-fact\n\n正文\n").name)

    def test_nested_name_not_misread_when_not_fm_ok(self):
        # 巢狀 `  name: fake` 不是頂層身分——非 fm_ok 檔也必須守住（對稱 TestIdentityExtraction 的 fm_ok 版）。
        d = _doc("---\nname: real\nmodified: 2026-08-09T01:00:00Z\nmetadata:\n  name: fake\n---\nb\n")
        self.assertFalse(d.fm_ok)
        self.assertEqual(d.name, "real")

    def test_fm_ok_identity_is_never_fabricated(self):
        # **真正的契約**（claude memid-r6 medium 改寫）：fm_ok 檔上跑的是 `_fm_ok_identity`，它給出的身分
        # 只能是 strict parse 的頂層 `name` 或 None——**永不捏造**。
        # 原本這裡釘的是「兩條路必須給同一個答案」，那句話是**假的**：40,854 份隨機 fm_ok 檔實測分歧 1.63%
        # （見 test_two_paths_diverge_on_yaml_linebreaks 把那個 class 釘住）。原樣本五個都不含 NEL/LS/PS，
        # 所以測不到 → 正是本檔 `TestFailClosedHardening` 自己在罵的「假測試」。
        for text in ("---\nname: a-b.c_d\n---\nx\n",
                     "---\nmetadata:\n  type: project\nname: real\n---\nx\n",
                     '---\nname: "quoted-slug"\ndesc: plain\n---\nx\n',
                     "---\ndesc: d\n---\nx\n",
                     "---\nname: has space\n---\nx\n",
                     "---\n_x: a\x85b\nname: fact-a\n---\nx\n"):
            with self.subTest(text=text):
                d = _doc(text)
                self.assertTrue(d.fm_ok)
                self.assertIn(d.name, (None, (d.frontmatter or {}).get("name")))

    def test_two_paths_diverge_on_yaml_linebreaks(self):
        # 已知且刻意的分歧 class（claude memid-r6）：strict 只切 `\n`（→ 含 NEL 的值是一個長字串、整段 parse
        # 得過），身分那條用 `_YAML_LINEBREAK` 切（→ 看到孤兒片段、沒有冒號 → 整段放棄）。
        # 今天不可利用：一份 doc 只會跑其中一條，而 fm_ok 檔跑的是 strict、答案正確。釘住是為了讓「哪天有人
        # 動 `_COLON_RE`／`_value` 而讓文件在兩條路之間搬家」這件事**會紅**，不是靜默通過。
        for sep in ("\x85", "\u2028", "\u2029"):
            with self.subTest(sep=hex(ord(sep))):
                d = _doc("---\n_x: a%sb\nname: fact-a\n---\nx\n" % sep)
                fm, _ = memory._split_frontmatter(memory._normalize_body(d.text))
                self.assertTrue(d.fm_ok)
                self.assertEqual(memory._fm_ok_identity(d.frontmatter), "fact-a")
                self.assertIsNone(memory._scan_identity(fm))
                self.assertEqual(d.name, "fact-a")          # 跑的是 strict → 正確

    def test_colon_rule_is_what_guards_the_linebreak_class(self):
        # 空白總表 row 3 的**承重點**（claude memid-r6 medium：原本的論證寫成「`_value` 對含 NEL 的值
        # fail-closed」，那是錯的）。hash 那條真正靠的是 `_COLON_RE`。
        # ⚠ **身分那條已於 codex memid-r7 改成整段放棄**（兩版 YAML 對這三個字元是不是換行不同調），
        # 所以下面身分的期望值是 None，不再是「跟 YAML 1.1 同讀法」。
        for sep in ("\x85", "\u2028", "\u2029"):
            with self.subTest(sep=hex(ord(sep))):
                v = "a%sb" % sep
                self.assertEqual(memory._value(v), (True, v))               # hash 路徑：**不**是 fail-closed
                self.assertEqual(memory._value("a%sname: evil" % sep), (False, None))   # 這道才是承重的
                self.assertIsNone(_doc("---\ndesc: a%sname: evil\n---\nb\n" % sep).name)
                self.assertIsNone(_doc("---\ndesc: a%sname: evil\nname: fact-a\n---\nb\n" % sep).name)

    def test_two_paths_agree_on_fm_ok_docs(self):
        # 防漂移：fm_ok 檔上，strict 的 `_fm_ok_identity` 與寬鬆掃描必須給同一個答案
        # ⚠ 這條**只在不含 NEL/LS/PS 的樣本上成立**（見上面兩個測試）；保留是因為它仍守得住
        # 「`_scan_identity` 在一般形狀上不可漂移」，但它**不是**身分正確性的保證。
        samples = [
            "---\nname: a-b.c_d\n---\nx\n",
            "---\nmetadata:\n  type: project\nname: real\n---\nx\n",
            '---\nname: "quoted-slug"\ndesc: plain\n---\nx\n',
            "---\ndesc: d\n---\nx\n",                       # 無 name → 兩邊都 None
            "---\nname: has space\n---\nx\n",               # 非 slug → 兩邊都 None
        ]
        for text in samples:
            with self.subTest(text=text):
                d = _doc(text)
                self.assertTrue(d.fm_ok)
                fm_text, _ = memory._split_frontmatter(memory._normalize_body(d.text))
                self.assertEqual(memory._scan_identity(fm_text), d.identity)


class TestIdentityYamlConformance(unittest.TestCase):
    """claude memid-r5 回歸守衛：**寬鬆身分掃描讀出來的 name，必須就是真 YAML 讀到的頂層 name。**

    那一輪用 PyYAML 當 oracle 實跑出三條捏造身分（工具讀得出身分、真 YAML 讀到的是別的東西或根本沒有
    `name`），三條都能從 `sync --apply` 的 local-deleted 與 `bootstrap --ignore` 走到「把捏造的身分寫進 hub
    永久墓碑」，而 `doctor --fix-memory-identity` 還會再確認一次（它的查證用的是同一支捏造出身分的萃取器）。
    違反的是 cardinal：**永不把語意不同的 memory 判成同一身分**。"""

    def test_name_type_guard_survives_a_trailing_comment(self):
        # F1 critical：型別守衛要驗**切完註解**的那一截。`name: 123 # tag` 的原始 val 不像數字（守衛放行），
        # 但真正當身分的 scalar 是 `123` → 與 `name: "123"`（真字串）折成同一身分。
        for lit in ("1", "123", "true", "false", "null", "~", "0755", "0x1f",
                    "on", "off", "yes", "no", "1.5", "12_3",
                    "2026-08-09", "2026-08-09T01:23:15.897Z"):
            with self.subTest(lit=lit):
                self.assertIsNone(_doc("---\nname: %s # note\n---\nb\n" % lit).name)
                self.assertIsNone(_doc("---\nname: %s\t# note\n---\nb\n" % lit).name)
        self.assertEqual(_doc('---\nname: "123"\n---\nb\n').name, "123")   # quoted ＝ 真字串，照常

    def test_escaped_closing_quote_is_not_a_closed_scalar(self):
        # F2 critical：`"C:\"`／`'it''` 的結尾引號是跳脫的，真 YAML 會繼續吃後面幾行 → 那份文件在 YAML 眼中
        # **完全沒有 name**，工具卻捏出 `fact-a`。`_is_quoted_scalar` 曾只比頭尾字元，於是 early return，
        # `_UNSAFE_LEAD` 那道沒跑到。
        self.assertIsNone(_doc('---\ndescription: "C:\\"\nname: fact-a\ntail: z"\n---\nb\n').name)
        self.assertIsNone(_doc("---\ndescription: 'it''\nname: fact-a\ntail: z'\n---\nb\n").name)
        self.assertIsNone(_doc('---\ndescription: "a"b"\nname: fact-a\n---\nb\n').name)
        # 真的閉合的引號值（含跳脫反斜線、含 `''` 跳脫引號）仍要能解出身分
        self.assertEqual(_doc('---\nname: real\ndesc: "a\\\\b"\n---\nb\n').name, "real")
        self.assertEqual(_doc("---\nname: real\ndesc: 'a''b'\n---\nb\n").name, "real")

    def test_comment_boundary_is_ascii_space_or_tab_only(self):
        # F3 high：YAML 只有 ASCII space/tab 開得了註解。Python 的 `\s` 還認 NBSP／全形空白（中文 IME）／
        # U+2000 區塊 → `name: fact-a<U+3000># 說明` 被切成 `fact-a`，真 YAML 讀到的是整串非 slug 值。
        for ws in ("\u00a0", "\u3000", "\u2009", "\u202f", "\u205f", "\u1680", "\x0c", "\x0b"):
            with self.subTest(ws=hex(ord(ws))):
                self.assertIsNone(_doc("---\nname: fact-a%s# why\n---\nb\n" % ws).name)
        self.assertEqual(_doc("---\nname: fact-a # why\n---\nb\n").name, "fact-a")     # r4 的修正還在
        self.assertEqual(_doc("---\nname: fact-a\t# why\n---\nb\n").name, "fact-a")

    def test_hash_path_comment_rule_stays_unicode(self):
        # 兩個註解判準**刻意不合併**：content_hash 那條（`_COMMENT_RE`）維持 Unicode `\s`，多認空白只是多
        # fail-closed（退整檔 raw hash，安全方向）；改它會平白動到既有檔案的 hash。這裡把「沒有順手改掉」釘住。
        self.assertFalse(_doc("---\nname: x\ndesc: a\u00a0# b\n---\nb\n").fm_ok)
        bare = _doc("---\nname: x\ndesc: a\u00a0# b\n---\nb\n")
        quoted = _doc('---\nname: x\ndesc: "a\u00a0# b"\n---\nb\n')
        self.assertNotEqual(memory.content_hash(bare), memory.content_hash(quoted))

    def test_version_ambiguous_linebreaks_are_undecidable(self):
        # codex memid-r7 critical：NEL/LS/PS 在 YAML **1.1** 是換行、**1.2** 不是（`b-char` 只有 LF/CR）。
        # 同一份文件因此有兩種合法讀法，而兩種讀法對「頂層有哪些鍵」的答案不同 ⇒ **押哪一版都會在另一版下
        # 捏造身分** ⇒ 不選邊，整段放棄。
        for sep in ("\x85", "\u2028", "\u2029"):
            with self.subTest(sep=hex(ord(sep))):
                # 押 1.1 去切會捏出來的：1.2 眼中 `# comment` 之後整行都是註解，mapping 裡根本沒有 name
                self.assertIsNone(
                    _doc("---\ndescription: safe # comment%sname: forged-name\n---\nbody\n" % sep).name)
                # 反方向：1.1 眼中 `name: hidden` 是真的頂層鍵，不切就看不到（codex memid-r1 當初修的）
                self.assertIsNone(_doc("---\ndesc: x%sname: hidden\n---\nb\n" % sep).name)
        # 一則**真的**叫 forged-name 的 memory 不受影響——這正是捏造身分會撞上的那一則
        self.assertEqual(_doc("---\nname: forged-name\n---\nb\n").name, "forged-name")

    def test_ambiguous_linebreak_gate_is_scan_path_only(self):
        # gate 只放在 `_scan_identity`，**strict 那條刻意不加**（加了會動到既有檔案的 content_hash）。
        # 之所以安全：strict 要能 parse 過，值裡就不能有 `: `（`_COLON_RE`）也不能有 ` #`（`_COMMENT_RE`），
        # 而那兩個正是「藏一個鍵」與「用註解吞掉一行」的必要條件。剩下能過 strict 的形狀，
        # **只有 YAML 1.2 讀得通**（1.1 下那份文件是 parse error），而我們的答案與 1.2 一致 → 不是捏造。
        for sep in ("\x85", "\u2028", "\u2029"):
            with self.subTest(sep=hex(ord(sep))):
                d = _doc("---\nname: fact-a\ndesc: x%sy\n---\nb\n" % sep)
                self.assertTrue(d.fm_ok)
                self.assertEqual(d.name, "fact-a")      # ＝ 1.2 的讀法；1.1 下這份文件根本不合法
                # 想藏鍵／想用註解吞行的，都過不了 strict，於是掉進上面那道 gate
                self.assertFalse(_doc("---\ndesc: a%sname: evil\n---\nb\n" % sep).fm_ok)
                self.assertFalse(_doc("---\ndesc: a # c%sname: evil\n---\nb\n" % sep).fm_ok)

    def test_block_scalar_headers_all_forms(self):
        # claude memid-r6 覆蓋缺口：既有測試只跑 `|`／`>`／`|-`／`>2`，chomping 與縮排指示子的其餘組合沒測。
        # 全部都要 None——區塊純量會吃掉後續行 ⇒ 後面 col-0 的 `name: real` 不再保證是頂層鍵。
        for ind in ("|", ">", "|-", "|+", ">-", ">+", "|2", "|4", ">2", ">4"):
            with self.subTest(ind=ind):
                self.assertIsNone(_doc("---\ndesc: %s\n  name: fake\nname: real\n---\nb\n" % ind).name)

    def test_anchors_aliases_merge_keys_and_tags(self):
        # claude memid-r6 覆蓋缺口：五個檔都沒測過這一類。merge key 最尖銳——PyYAML 會把 `name: anchored`
        # 併進頂層，所以「信工具的 None」與「信 YAML」對這份文件有沒有身分的看法**不同**。fail-closed 是對的。
        self.assertIsNone(_doc("---\nname: &a fact-a\n---\nb\n").name)
        self.assertIsNone(_doc("---\nbase: &a fact-a\nname: *a\n---\nb\n").name)
        self.assertIsNone(_doc("---\nbase: &b\n  name: anchored\n<<: *b\n---\nb\n").name)
        self.assertIsNone(_doc("---\nname: !!str 123\n---\nb\n").name)
        self.assertIsNone(_doc("---\ndata: !!binary aGk=\nname: fact-a\n---\nb\n").name)

    def test_explicit_document_markers_and_exotic_keys(self):
        # claude memid-r6 覆蓋缺口：圍欄內的 `...`／指令行／explicit key／quoted key 都沒測過。
        self.assertIsNone(_doc("---\nname: fact-a\n...\nname: evil\n---\nb\n").name)
        self.assertIsNone(_doc("---\n%YAML 1.2\nname: fact-a\n---\nb\n").name)
        self.assertIsNone(_doc("---\n? name\n: evil\nname: fact-a\n---\nb\n").name)
        self.assertIsNone(_doc('---\n"name": evil\nname: fact-a\n---\nb\n').name)
        # 正文裡自己帶 `---` 不影響：圍欄在第一個收尾處就關了
        self.assertEqual(_doc("---\nname: fact-a\n---\n\nbody\n---\nname: evil\n---\n").name, "fact-a")

    def test_multiline_flow_continuation_hiding_a_name(self):
        # claude memid-r6：多行 flow 的**續行**帶 `name:` 才是會出事的形狀，既有測試只測了開頭那行。
        self.assertIsNone(_doc("---\nmeta: {a: 1,\n  name: evil}\nname: fact-a\n---\nb\n").name)
        self.assertIsNone(_doc("---\ntags: [a,\nname: evil\n---\nb\n").name)

    def test_no_two_documents_share_an_identity(self):
        # I5 當成性質來測：三條捏造身分各自會與一份**語意不同**的真文件撞在一起。
        docs = {
            "int-named":    "---\nname: 123 # tag\n---\nA\n",
            "str-named":    '---\nname: "123"\n---\nB\n',
            "nbsp-comment": "---\nname: fact-a\u00a0# why\n---\nC\n",
            "clean":        "---\nname: fact-a\n---\nD\n",
            "escaped-dq":   '---\ndescription: "C:\\"\nname: fact-a\ntail: z"\n---\nE\n',
            "escaped-sq":   "---\ndescription: 'it''\nname: fact-a\ntail: z'\n---\nF\n",
        }
        seen: dict[str, str] = {}
        for k, text in docs.items():
            nm = _doc(text).name
            if nm is not None:
                self.assertNotIn(nm, seen, "%s 與 %s 撞成同一身分 %r" % (k, seen.get(nm), nm))
                seen[nm] = k
        self.assertEqual(seen, {"123": "str-named", "fact-a": "clean"})   # 只有真的有 name 的那兩份


class TestWhitespaceClassLedger(unittest.TestCase):
    """把 `memory.py` 的「空白／分隔判準總表」釘住（2026-08-20 窮舉）。

    這條 class 在 review 裡連中三輪（r1 換行字元、r3 key/value 兩端、r5 註解起點），每次都是「又漏一處」。
    表列七處各自偏哪一邊是**刻意決定**，不是巧合——這個測試存在的意義是：任何一處被改成另一個方向，
    都必須是有人在這裡明確改掉判準，而不是某次重構順手 `.strip()` 一下就靜默翻掉。

    **不變的方向**：可以「嚴」（擋掉 YAML 會接受的 → 過度阻擋、凍結，不丟資料），
    絕不可以「寬」（接受 YAML 不接受的 → 捏造身分或壓同 hash）。"""

    def test_1_2_fence_whitespace(self):
        self.assertTrue(memory._is_fence("---"))
        self.assertTrue(memory._is_fence("--- "))          # 尾隨半形空格：容忍
        self.assertFalse(memory._is_fence("---\t"))        # 嚴：YAML 接受，我們拒（→ raw hash）
        self.assertFalse(memory._is_fence("---\u00a0"))    # NBSP 不是圍欄 cosmetic（codex gate2）
        self.assertFalse(memory._is_fence("---\u3000"))
        self.assertFalse(memory._is_fence("\u00a0---"))    # 與 YAML 同向：那是內容不是縮排
        self.assertFalse(memory._is_fence(" ---"))
        d = _doc("---\t\nname: fact-a\n---\nb\n")
        self.assertFalse(d.fm_ok)
        self.assertIsNone(d.name)                          # 整檔退 raw hash ＝ fail-closed

    def test_3_linebreak_split_differs_by_path_on_purpose(self):
        # strict 那條只切 `\n`；身分那條**先擋**：只要出現 NEL/LS/PS 就整段放棄（codex memid-r7 critical）。
        # 理由是兩版 YAML 對這三個字元是不是換行不同調，押哪一版都會在另一版下捏造身分 → 不選邊。
        for sep in ("\x85", "\u2028", "\u2029"):
            with self.subTest(sep=hex(ord(sep))):
                d = _doc("---\ndesc: a%sname: evil\n---\nb\n" % sep)
                fm, _ = memory._split_frontmatter(memory._normalize_body(d.text))
                self.assertFalse(d.fm_ok)
                self.assertIsNone(memory._parse_frontmatter_block(fm))
                self.assertIsNone(d.name)                  # r7：兩版 YAML 不同調 → 不選邊，整段放棄

    def test_4_key_value_strip_uses_yaml_ws_only(self):
        self.assertIsNone(_doc("---\nname: fact-a\u00a0\n---\nb\n").name)   # 值尾 NBSP → 非 slug
        self.assertEqual(_doc("---\nname: fact-a \n---\nb\n").name, "fact-a")
        # 值尾 tab：PyYAML 與 ruamel **都**報錯，但 YAML 1.2 的 `s-b-comment` 允許 plain scalar
        # 後面接 `s-white+`，尾隨空白本來就不入值 ⇒ **規格站在我們這邊，那是兩個 parser 共用的
        # 實作嚴格性**（2026-08-20 用 ruamel 1.2 實跑確認；兩者 `scan_plain` 相似度 0.87＝同一支 fork）。
        self.assertEqual(_doc("---\nname: fact-a\t\n---\nb\n").name, "fact-a")
        self.assertIsNone(_doc("---\n\u00a0name: evil\n---\nb\n").name)     # 鍵首 NBSP → 不是頂層 name
        self.assertIsNone(_doc("---\nname\u00a0: evil\n---\nb\n").name)

    def test_5_colon_rule_stays_fail_closed_on_hash_path(self):
        for v in ("a: b", "a:\tb", "a:\u00a0b", "a:\u3000b", "a:"):
            with self.subTest(v=v):
                self.assertEqual(memory._value(v), (False, None))

    def test_7_blank_check_is_wider_than_yaml_and_that_is_safe(self):
        # 唯一一處「寬」：整檔只有 Unicode 空白 → BLANK。安全的理由是 BLANK 的 content_hash 是 None、
        # 不參與 diff ⇒ 沒有碰撞面；效果只是這些檔不同步。
        for s in ("   \n", "\u00a0", "\u3000", "\x0b"):
            with self.subTest(s=repr(s)):
                d = _doc(s)
                self.assertEqual(d.state.name, "BLANK")
                self.assertIsNone(memory.content_hash(d))


class TestListingLongPath(unittest.TestCase):
    r"""codex longpath-r2 High 回歸守衛：**非 staging** 的 >260 memory/ 夾必須維持 fail-closed。

    `reparse_kind` 預設 plain（長路徑僅 memory-merge staging opt-in）；否則深 memory/ 夾的 lstat 過關、
    但後續 plain is_dir()/iterdir() 260-bound 失敗 → `list_memory_files` 誤回 {}（看似空）→ 驅動
    local-deleted 抑制真實 memory。此測驗「深夾不會被誤當空夾」。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())   # 非 TemporaryDirectory：其 cleanup 無法刪 >260 深夾

    def tearDown(self):
        shutil.rmtree(atomicio.os_path(self.tmp), ignore_errors=True)   # \\?\ → 遞迴刪深路徑

    def test_deep_memory_dir_not_seen_as_empty(self):
        seg = "n" * 130
        deep_mem = self.tmp / seg / seg / "memory"                 # >260
        os.makedirs(atomicio.os_path(deep_mem), exist_ok=True)     # setup 以 \\?\ 建深夾
        atomicio.atomic_create_bytes(deep_mem / "a.md", b"---\nname: a\n---\nx\n", long_path=True)
        try:
            os.lstat(str(deep_mem))   # plain lstat 能否處理 >260 決定本平台分支
            native_long = True
        except OSError:
            native_long = False
        if native_long:              # Linux / Windows LongPaths-ON：原生 >260 → 正常列舉（**非空**）
            self.assertIn("a.md", memory.list_memory_files(deep_mem))
        else:                        # Windows LongPaths-OFF：plain reparse_kind→os.lstat raise→"other"
            with self.assertRaises(memory.UnsafeMemoryDir):   # fail-closed；**不可**回 {}（否則抑制真實 memory）
                memory.list_memory_files(deep_mem)


if __name__ == "__main__":
    unittest.main()
