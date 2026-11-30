from types import SimpleNamespace

import pytest

from backend.retrieval.hybrid import _rrf_fuse, retrieve
from backend.rag import generator


def test_rrf_rewards_agreement_without_duplicate_votes():
    ranked = _rrf_fuse([(0, .9), (1, .8), (0, .7)], [(1, 20), (2, 10)])
    assert ranked[0][0] == 1
    assert dict(ranked)[0] == pytest.approx(1 / 61)


def test_rrf_stable_ties():
    assert [i for i, _ in _rrf_fuse([(2, 1)], [(1, 1)])] == [1, 2]


def test_invalid_query_without_model():
    with pytest.raises(ValueError):
        retrieve(" ")
    with pytest.raises(ValueError):
        retrieve("query", k=0)


class Unavailable(Exception):
    status_code = 503


def chunk(text):
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text))])


@pytest.mark.parametrize("partial", [False, True])
def test_retry_only_before_emission(monkeypatch, partial):
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            def failed():
                if partial:
                    yield chunk("partial")
                raise Unavailable()
            return failed()
        return iter([chunk("complete")])
    monkeypatch.setattr(generator, "_client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    monkeypatch.setattr(generator.time, "sleep", lambda _: None)
    if partial:
        stream = generator.generate_stream("test")
        assert next(stream) == "partial"
        with pytest.raises(Unavailable):
            next(stream)
        assert len(calls) == 1
    else:
        assert list(generator.generate_stream("test")) == ["complete"]
        assert len(calls) == 2
