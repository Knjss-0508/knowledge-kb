from pathlib import Path


FRONTEND = (
    Path(__file__).resolve().parents[2] / "frontend" / "index.html"
).read_text(encoding="utf-8")


def test_knowledge_workbench_exposes_merge_entrypoint() -> None:
    assert 'v-if="can(\'knowledge:merge\') && canMergeKnowledge(r)"' in FRONTEND
    assert '@click="openKnowledgeMerge(r)"' in FRONTEND
    assert "canMergeKnowledge: function(row)" in FRONTEND
    assert "isMergedKnowledge: function(row)" in FRONTEND
    assert "&& !isMergedKnowledge(r)" in FRONTEND


def test_merge_dialog_previews_candidates_and_single_reply() -> None:
    assert 'v-if="mergeDlg.open"' in FRONTEND
    assert "loadMergeCandidates: function()" in FRONTEND
    assert "/merge-candidates?limit=30" in FRONTEND
    assert "/merge-preview" in FRONTEND
    assert "/merge'" in FRONTEND or "/merge\"" in FRONTEND
    assert 'v-model="mergeDlg.preview.title"' in FRONTEND
    assert 'v-model="mergeDlg.preview.recommended_reply"' in FRONTEND
    assert "推荐回复（只保留这一条）" in FRONTEND


def test_merge_action_sends_only_one_recommended_reply_and_subtitles() -> None:
    start = FRONTEND.index("applyKnowledgeMerge: function()")
    end = FRONTEND.index("knowledgeTotalPages: function()", start)
    markup = FRONTEND[start:end]
    assert "duplicate_ids:ids" in markup
    assert "title:preview.title" in markup
    assert "subtitles:" in markup
    assert "recommended_reply:preview.recommended_reply" in markup
