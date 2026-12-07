"""Gemini connection (llm.py), tested with a fake HTTP server: no key or network needed."""
import os, sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import drafter, llm


class Resp:
    def __init__(self, code, data=None, text=""):
        self.status_code, self._data, self.text = code, data, text

    def json(self):
        return self._data


def answer(text):
    return Resp(200, {"candidates": [{"content": {"parts": [{"text": "(thinking)", "thought": True}, {"text": text}]}}]})


@pytest.fixture()
def gemini(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_MODEL_FAST", raising=False)
    calls = []

    def make(responses):
        it = iter(responses)

        def post(url, **kw):
            calls.append((url, kw))
            return next(it)
        return post
    return make, calls


def test_provider_choice(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert llm.provider() is None and llm.default() is None
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert llm.provider() == "gemini" and llm.default() is llm.call_gemini
    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert llm.default() is None


def test_gemini_request_shape_and_answer(gemini, monkeypatch):
    make, calls = gemini
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.7-flash")                 # any model name you choose
    out = llm.call_gemini("hello", post=make([answer("Hi there")]))
    assert out == "Hi there"                                                 # 'thought' parts are skipped
    url, kw = calls[0]
    assert url.endswith("/models/gemini-3.7-flash:generateContent")
    assert kw["headers"]["x-goog-api-key"] == "test-key" and "key=" not in url    # key in a header, not the URL
    assert kw["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert kw["json"]["contents"][0]["parts"][0]["text"] == "hello"


def test_overloaded_model_falls_back_to_fast_model(gemini):
    make, calls = gemini
    out = llm.call_gemini("x", post=make([Resp(503, text="high demand"), answer("from lite")]))
    assert out == "from lite"
    assert [c[0].rsplit("/", 1)[1] for c in calls] == ["gemini-3.8-flash:generateContent",
                                                        "gemini-3.5-flash-lite:generateContent"]


def test_bad_key_is_not_retried_and_raises(gemini):
    make, calls = gemini
    with pytest.raises(llm.LLMError):
        llm.call_gemini("x", post=make([Resp(400, text="API key not valid")]))
    assert len(calls) == 1


def test_gemini_rewrite_still_goes_through_the_number_guardrail(gemini, monkeypatch):
    make, _ = gemini
    lines = [dict(material="Carbomer_Ultrez_20", qty=1_000_000, unit="g", needed_by="2026-07-10")]
    monkeypatch.setattr(llm, "call_gemini", lambda p, *a, **k: "Please quote Carbomer 1,000 kg by 2026-07-10, "
                                                                 "we expect 15% discount")
    text, src = drafter.draft_message("Clariant", "RFQ-1", lines, "en", rfq=True)
    assert src == "template" and "15%" not in text                           # invented number -> refused
    monkeypatch.setattr(llm, "call_gemini", lambda p, *a, **k: "Hello Clariant, for RFQ-1 please send your price, "
                                                                 "lead time and MOQ for Carbomer_Ultrez_20, 1,000 kg, "
                                                                 "needed by 2026-07-10.")
    text, src = drafter.draft_message("Clariant", "RFQ-1", lines, "en", rfq=True)
    assert src == "llm" and "1,000 kg" in text


def test_gemini_failure_falls_back_to_template(gemini, monkeypatch):
    def down(p, *a, **k):
        raise llm.LLMError("network down")
    monkeypatch.setattr(llm, "call_gemini", down)
    lines = [dict(material="X", qty=5000, unit="g", needed_by="2026-07-10")]
    text, src = drafter.draft_message("S", "RFQ-1", lines, "ar", rfq=True)
    assert src == "template" and "5 كجم" in text


# ---------------------------------------------------------------- company search -> CSV -> person checks -> import
import json, shutil

import companies as co
import discover
from agent import ReplenishmentAgent
from config import Config
from test_agent import SOURCE_DB

FOUND = [
    {"name": "Nile Glycerin Trading (TEST)", "city": "Cairo", "phone": "0103-3330-150", "email": "sales@nile-gly.invalid",
     "website": "https://nile-gly.invalid", "products": "Glycerin USP 99.5%", "source_url": "https://nile-gly.invalid/contact"},
    {"name": "No Source Co", "phone": "01012345678", "source_url": None},                      # cannot be checked
    {"name": "Bad Email Co", "email": "not-an-email", "phone": "+20 2 2591 0000",
     "source_url": "https://www.yellowpages.com.eg/en/profile/bad-email"},
    {"name": "", "source_url": "https://x.invalid"},
]


def grounded(rows):
    data = {"candidates": [{"content": {"parts": [{"text": "Here you go:\n" + json.dumps(rows)}]},
                            "groundingMetadata": {"groundingChunks": [{"web": {"uri": "https://vertexaisearch.invalid/r1",
                                                                               "title": "nile-gly.invalid"}}]}}]}
    return lambda url, **kw: (sent.append(kw["json"]) or Resp(200, data))


sent = []


@pytest.fixture()
def agent(tmp_path):
    p = tmp_path / "w.db"
    shutil.copy(SOURCE_DB, p)
    return ReplenishmentAgent(Config(db_path=str(p)))


def test_search_keeps_only_checkable_rows_and_import_needs_a_person(agent, gemini, tmp_path):
    res = discover.search(agent.con, agent.env_id, "Glycerin_BP_99.5", "chemical", limit=5, post=grounded(FOUND))
    assert sent[-1]["tools"] == [{"google_search": {}}]                                   # Google Search was on
    names = [r["name"] for r in res["rows"]]
    assert names == ["Nile Glycerin Trading (TEST)", "Bad Email Co"]
    assert any("No Source Co" in d for d in res["dropped"])
    nile, bad = res["rows"]
    assert nile["phone"] == "+201033330150" and nile["whatsapp"] == "+201033330150" and nile["verified_by"] == ""
    assert bad["email"] == "" and bad["phone"] == "+20225910000"
    assert res["google_sources"][0]["title"] == "nile-gly.invalid"
    assert agent.con.execute("SELECT COUNT(*) FROM ext_companies").fetchone()[0] == 0     # nothing saved by search
    path = discover.write_csv(res["rows"], "Glycerin_BP_99.5", str(tmp_path))
    text = open(path, encoding="utf-8-sig").read()
    imp = co.import_csv(agent.con, agent.env_id, text, "sara")
    assert imp["created"] == 0 and imp["not_verified_not_imported"] == 2                   # nobody checked yet
    text = text.replace("gemini_search,,,", "gemini_search,,sara,", 1)                     # sara checks row 1 only
    imp = co.import_csv(agent.con, agent.env_id, text, "sara")
    assert imp["created"] == 1 and imp["waiting_for_check"] == ["Bad Email Co"]
    row = agent.con.execute("SELECT * FROM ext_companies").fetchone()
    assert row["verified_by"] == "sara" and row["source"] == "gemini_search"
    assert row["source_url"] == "https://nile-gly.invalid/contact"
    assert [d["name"] for d in co.matching(agent.con, agent.env_id, "Glycerin_BP_99.5", "chemical")] == [row["name"]]


def test_search_without_gemini_is_refused(agent, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "none")
    with pytest.raises(llm.LLMError):
        discover.search(agent.con, agent.env_id, "Glycerin_BP_99.5", "chemical")


def test_old_csv_without_verified_by_column_still_imports(agent):
    imp = co.import_csv(agent.con, agent.env_id, "name,phone\nA Co,01011112222\n", "sara")
    assert imp["created"] == 1 and imp["not_verified_not_imported"] == 0
