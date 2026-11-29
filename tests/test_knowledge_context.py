"""Recall must stay inside one brand and one language, and never break a draft."""

from __future__ import annotations

import sqlite3

import pytest

from myUtils import knowledge_context as K, knowledge_index

PROFILE = {"slug": "sw", "default_language": "zh-Hant"}
MEDIA = {"topic": "肛交前該怎麼準備"}


def _hit(text: str, score: float = 0.6, title: str = "潮吹") -> dict:
    return {"text": text, "score": score, "title": title}


def _wire(
    monkeypatch,
    tmp_path,
    hits,
    *,
    captured=None,
    embed=None,
    seed=True,
    seed_lang="zh-Hant",
    seed_profile="sw",
):
    """Point the module at a throwaway db and stub the network and the index.

    The db is seeded through the real ``ensure_schema``/``upsert_document`` so
    the "does this brand+language have anything?" gate is genuinely exercised
    rather than monkeypatched away.
    """
    db = tmp_path / "db.sqlite"
    if seed:
        conn = sqlite3.connect(db)
        knowledge_index.ensure_schema(conn)
        knowledge_index.upsert_document(
            conn,
            page_id="page-1",
            profile=seed_profile,
            lang=seed_lang,
            title="既有文章",
            url=None,
            published_at=None,
            summary="summary",
            chunks=["既有的內容片段"],
            vectors=[[0.1, 0.2]],
            model="test-model",
        )
        conn.commit()
        conn.close()
    else:
        db.touch()
    monkeypatch.delenv("SAU_RAG_CONTEXT", raising=False)
    monkeypatch.setattr(K, "_db_path", lambda *_args, **_kwargs: db)
    monkeypatch.setattr(
        K.llm_client, "embed", embed if embed is not None else lambda texts, **_kw: [[0.5, 0.5]]
    )

    def fake_search(conn, *, profile, lang, query_vector, k=5):
        if captured is not None:
            captured.update(profile=profile, lang=lang, k=k, query=query_vector)
        return hits

    monkeypatch.setattr(K.knowledge_index, "search", fake_search)
    return db


def test_queries_only_the_requested_brand_and_language(monkeypatch, tmp_path):
    captured = {}
    _wire(monkeypatch, tmp_path, [_hit("準備工作：潤滑劑一瓶")], captured=captured)

    K.related_material(PROFILE, "zh-Hant", MEDIA)

    assert captured["profile"] == "sw"
    assert captured["lang"] == "zh-Hant"
    assert captured["query"] == [0.5, 0.5]


def test_simplified_chinese_is_refused_rather_than_served_traditional(monkeypatch, tmp_path):
    captured = {}
    _wire(monkeypatch, tmp_path, [_hit("準備工作")], captured=captured)

    assert K.related_material(PROFILE, "zh-Hans", MEDIA) == ""
    assert captured == {}, "a simplified-Chinese draft must not query the traditional index at all"


def test_profile_outside_the_index_is_never_queried(monkeypatch, tmp_path):
    captured = {}
    _wire(monkeypatch, tmp_path, [_hit("準備工作")], captured=captured)

    assert K.related_material({"slug": "money-systems-lab"}, "en", {"topic": "t"}) == ""
    assert captured == {}


def test_disabled_by_environment(monkeypatch, tmp_path):
    captured = {}
    _wire(monkeypatch, tmp_path, [_hit("準備工作")], captured=captured)
    monkeypatch.setenv("SAU_RAG_CONTEXT", "off")

    assert K.related_material(PROFILE, "zh-Hant", MEDIA) == ""
    assert captured == {}


def test_embed_failure_never_raises(monkeypatch, tmp_path):
    def boom(*_args, **_kwargs):
        raise RuntimeError("gateway down")

    _wire(monkeypatch, tmp_path, [], embed=boom)

    assert K.related_material(PROFILE, "zh-Hant", MEDIA) == ""


def test_search_failure_never_raises(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, [])
    monkeypatch.setattr(
        K.knowledge_index, "search", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no table"))
    )

    assert K.related_material(PROFILE, "zh-Hant", MEDIA) == ""


def test_empty_topic_returns_nothing(monkeypatch, tmp_path):
    captured = {}
    _wire(monkeypatch, tmp_path, [_hit("準備工作")], captured=captured)

    assert K.related_material(PROFILE, "zh-Hant", {"topic": "  "}) == ""
    assert captured == {}


def test_metadata_chunks_are_not_offered_as_context(monkeypatch, tmp_path):
    hits = [
        _hit("Publish pack / 📦 發布包", score=0.9, title="包"),
        _hit("SEO title: something", score=0.9, title="seo"),
        _hit("四十四歲的焦慮不會因為讀完一頁就消失", score=0.7, title="焦慮"),
    ]
    _wire(monkeypatch, tmp_path, hits)

    block = K.related_material(PROFILE, "zh-Hant", MEDIA)

    assert "四十四歲的焦慮" in block
    assert "Publish pack" not in block
    assert "SEO title" not in block


def test_weak_hits_are_dropped(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, [_hit("不相干的內容", score=K.MIN_SCORE - 0.01)])

    assert K.related_material(PROFILE, "zh-Hant", MEDIA) == ""


def test_links_and_markup_are_stripped(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, [_hit("## 標題 https://sexualwill.com 內文 **粗體**")])

    block = K.related_material(PROFILE, "zh-Hant", MEDIA)

    assert "http" not in block
    assert "##" not in block
    assert "**" not in block
    assert "內文" in block


def test_block_names_itself_as_reference_not_copy(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, [_hit("準備工作：潤滑劑一瓶")])

    block = K.related_material(PROFILE, "zh-Hant", MEDIA)

    assert "PREVIOUSLY PUBLISHED ON THIS BRAND" in block
    assert "do not repeat" in block


def test_block_respects_its_budget(monkeypatch, tmp_path):
    hits = [_hit("長" * 240, title=f"t{i}") for i in range(10)]
    _wire(monkeypatch, tmp_path, hits)

    block = K.related_material(PROFILE, "zh-Hant", MEDIA)

    assert len(block) <= K.MAX_BLOCK_CHARS + 200  # header + footer allowance


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("en", "en"),
        ("EN", "en"),
        ("zh-Hant", "zh-Hant"),
        ("zh-TW", "zh-Hant"),
        ("zh_Hant", "zh-Hant"),
        ("zh-Hans", None),
        ("zh-CN", None),
        ("bilingual", None),
        ("en,zh-Hant", "en"),
        ("zh-Hant,en", "zh-Hant"),
        ("en+zh-Hant", "en"),
        ("", None),
        (None, None),
    ],
)
def test_index_language_mapping(value, expected):
    assert K.index_language(value) == expected


def test_a_language_with_no_indexed_rows_never_embeds(monkeypatch, tmp_path):
    """No rows for the pair means no network call - not a wasted round trip."""

    def must_not_embed(*_args, **_kwargs):
        raise AssertionError("embed() must not be called when the index is empty for the pair")

    _wire(monkeypatch, tmp_path, [_hit("準備工作")], embed=must_not_embed, seed_lang="zh-Hant")

    assert K.related_material(PROFILE, "en", {"topic": "anal sex preparation"}) == ""


def test_brand_with_no_rows_never_embeds(monkeypatch, tmp_path):
    def must_not_embed(*_args, **_kwargs):
        raise AssertionError("embed() must not be called for an unindexed brand")

    _wire(monkeypatch, tmp_path, [_hit("準備工作")], embed=must_not_embed, seed_profile="nw")

    assert K.related_material(PROFILE, "zh-Hant", MEDIA) == ""
