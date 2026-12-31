import json

import pytest
from sqlalchemy import func, select

from app.db.__main__ import DEFAULT_CATALOG, status
from app.db.ideas import import_file
from app.db.models import Idea, IdeaSource


def test_real_catalog_twice(sessions):
    with sessions.begin() as session:
        first = import_file(session, DEFAULT_CATALOG)
    with sessions.begin() as session:
        second = import_file(session, DEFAULT_CATALOG)
        assert (first.new_sources, first.new_ideas) == (717, 715)
        assert (second.new_sources, second.new_ideas) == (0, 0)
        assert first.source_key == second.source_key
        info = status(session)
        assert info["ready"] and info["sources"] == 717 and info["ideas"] == 715
        records = {row.source_no: row for row in session.scalars(select(IdeaSource))}
        assert set(records) == {str(i) for i in range(1, 718)}
        assert sum(r.prior_uses for r in records.values()) == 660
        assert records["628"].idea_id == records["653"].idea_id
        assert records["631"].idea_id == records["654"].idea_id
        assert [records[k].prior_uses for k in ("628", "653", "631", "654")] == [0, 1, 1, 1]
        assert records["1"].origin["encoding"] == "gbk"
        assert session.get(Idea, records["1"].idea_id).title.startswith("流浪猫收容所")
        assert session.get(Idea, records["499"].idea_id).title.startswith("黑洞吞噬")


def test_normalization_preserves_raw_text_and_distinct_provenance(tmp_path, sessions):
    path = tmp_path / "ideas.csv"
    path.write_bytes('序号,创意描述,调用次数\r\n01,"  第一行\r\n第二行 ",0\r\n'.encode("utf-8-sig"))
    alternate = tmp_path / "ideas.json"
    alternate.write_text(
        json.dumps(
            [
                {"source_no": 1, "description": "第一行\n第二行", "prior_uses": 2},
                {"序号": 2, "创意描述": "第一行\n不同内容", "调用次数": 0},
            ]
        ),
        encoding="utf-8",
    )
    with sessions.begin() as session:
        first = import_file(session, path)
        second = import_file(session, alternate)
        assert first.new_ideas == 1 and (second.new_ideas, second.new_sources) == (1, 2)
        raw = session.get(IdeaSource, (first.source_key, "01"))
        assert (
            raw.raw_description == "  第一行\r\n第二行 " and raw.origin["encoding"] == "utf-8-sig"
        )
        idea = session.get(Idea, raw.idea_id)
        assert idea.description == "第一行\n第二行" and idea.title == "第一行"
        assert session.get(IdeaSource, (second.source_key, "1")).idea_id == idea.id
        assert session.get(IdeaSource, (second.source_key, "2")).idea_id != idea.id


def test_bad_inputs_leave_no_partial_rows(tmp_path, sessions):
    path = tmp_path / "bad.csv"
    for row in ("2, ,1", "2,x,-1", "2,x,2147483648", "2,y,1.5", "1,重复,1", "2,x,0,1"):
        path.write_text("序号,创意描述,调用次数\n1,合法,0\n" + row, encoding="utf-8")
        with pytest.raises(ValueError, match="序号"), sessions.begin() as session:
            import_file(session, path)
    with sessions.begin() as session:
        assert session.scalar(select(func.count()).select_from(Idea)) == 0
        assert session.scalar(select(func.count()).select_from(IdeaSource)) == 0
