import json
import re

import pytest

from apex import idea_mill as im
from apex.desk.llm import AbliterationClient, LLMError, LLMReply


def good(name="stablecoin_mint_lag", **kw):
    return {**{f: "x" for f in im.REQUIRED}, "name": name, **kw}


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


def reply(content, finish="stop"):
    return {"model": "m", "usage": {"total_tokens": 7}, "choices": [{"finish_reason": finish, "message": {"content": content, "reasoning": "hidden"}}]}


class Fake:
    def __init__(self, text):
        self.text = text

    def complete(self, system, user, search=False):
        if isinstance(self.text, Exception):
            raise self.text
        return LLMReply(self.text, "fake", "m", {"total_tokens": 10})


def test_client_sends_key_and_returns_content_not_reasoning():
    seen = {}

    def post(url, json, headers, timeout):
        seen.update(url=url, body=json, headers=headers)
        return Resp(200, reply("\n\n[1]"))

    r = AbliterationClient("k", post=post).complete("s", "u")
    assert r.text == "[1]" and r.usage == {"total_tokens": 7}
    assert seen["url"].startswith("https://api.abliteration.ai/") and seen["headers"]["Authorization"] == "Bearer k"
    assert seen["body"]["messages"][0] == {"role": "system", "content": "s"}


@pytest.mark.parametrize("resp", [Resp(200, reply("[1", "length")), Resp(200, reply("  ")), Resp(200, {"choices": []}), Resp(401, {"error": "no"})])
def test_client_raises_on_bad_replies_without_the_key(resp):
    with pytest.raises(LLMError) as e:
        AbliterationClient("secret-key", post=lambda *a, **k: resp).complete("s", "u")
    assert "secret-key" not in str(e.value)


def test_tried_names_finds_clusters_and_table_rows_but_not_other_code():
    log = "**Cluster 194: `kimchi_rel`.** text\n### Cluster 137: `pm_btc`\n| `net_band` | 2.30 |\nThe file `apex/hl_flow.py` and `other_thing` here\n"
    assert im.tried_names(log) == ["kimchi_rel", "net_band", "pm_btc"]


def test_brief_carries_no_results():
    """The brief leaves the machine. It must not hold the log's figures, whatever the log holds."""
    log = "**Cluster 1: `some_edge`.** Sharpe 2.35, holdout +30.6 %\n| `net_band` | 2.30, +30.3 % |\n"
    brief = im.build_brief("mechanism", 5, im.tried_names(log))
    assert "some_edge" in brief and "net_band" in brief
    assert "2.35" not in brief and "30.6" not in brief and "2.30" not in brief
    assert not re.search(r"sharpe|holdout", brief, re.I)


def test_real_log_yields_many_names_and_real_brief_has_no_figures():
    tried = im.tried_names(im.EDGE_LOG.read_text(encoding="utf-8"))
    assert len(tried) > 100 and "kimchi_rel" in tried and "weekend_fade" in tried
    assert not any(re.search(r"\d+\.\d+", n) for n in tried)
    assert not re.search(r"sharpe|holdout|ABLITERATION", im.build_brief("forced_flow", 5, tried) + im.SYSTEM, re.I)


@pytest.mark.parametrize("text", ["[" + json.dumps(good()) + "]", "Sure:\n```json\n[" + json.dumps(good()) + "]\n```"])
def test_parse_accepts_array_with_wrapping(text):
    assert im.parse_ideas(text)[0]["name"] == "stablecoin_mint_lag"


@pytest.mark.parametrize("text", ["no ideas", '{"a": 1}', "[broken"])
def test_parse_rejects_non_arrays(text):
    with pytest.raises(ValueError):
        im.parse_ideas(text)


def test_screen_passes_a_good_idea():
    assert im.screen(good(), ["kimchi_rel"]) == []


@pytest.mark.parametrize("idea,word", [
    ({**good(), "falsifier": ""}, "missing falsifier"),
    (good(signal="spoof the book then lift"), "prohibited"),
    (good(mechanism="push the oracle up, then close"), "prohibited"),
    (good(signal="trigger liquidations on thin coins"), "prohibited"),
    (good(signal="martingale on losses"), "prohibited"),
    (good(inputs="Glassnode SOPR"), "unreadable"),
    (good(universe="Bybit perps"), "unreadable"),
    (good(name="kimchi_rel"), "repeats"),
])
def test_screen_rejects(idea, word):
    assert any(word in w for w in im.screen(idea, ["kimchi_rel"]))


def test_screen_bans_front_running_in_our_signal_only():
    assert im.screen(good(mechanism="retail front-runs the snapshot, then exits"), ["kimchi_rel"]) == []
    assert any("prohibited" in w for w in im.screen(good(signal="front-run the client order"), ["kimchi_rel"]))
    assert any("prohibited" in w for w in im.screen(good(mechanism="retail front-runs, and we spoof"), ["kimchi_rel"]))


def test_mill_splits_queue_and_rejects_and_drops_repeats_across_lenses():
    text = json.dumps([good("fresh_idea"), good("kimchi_rel"), good("bad_one", signal="wash trading")])
    out = im.mill(Fake(text), lenses=["mechanism", "behaviour"], tried=["kimchi_rel"])
    assert [q["name"] for q in out["queue"]] == ["fresh_idea"]
    assert {r["name"] for r in out["rejected"]} == {"fresh_idea", "kimchi_rel", "bad_one"}
    assert out["status"] == "unregistered, not trials" and out["total_tokens"] == 20


def test_one_failed_lens_is_reported_and_does_not_invent_ideas():
    out = im.mill(Fake(LLMError("abliteration: HTTP 500")), lenses=["mechanism"], tried=[])
    assert out["queue"] == [] and "HTTP 500" in out["errors"]["mechanism"]


class Scripted:
    """Answers by which stage is calling, and records what each stage was sent."""
    def __init__(self, kids, score=7):
        self.kids, self.score, self.sent = kids, score, []

    def complete(self, system, user, search=False):
        self.sent.append((system, user))
        if system == im.ATTACK_SYSTEM:
            rows = [{"name": i["name"], "fatal_flaw": "f", "survival": self.score} for i in json.loads(user)]
            rows.append({"name": "invented_by_model", "survival": 10})
            return LLMReply(json.dumps(rows), "fake", "m", {"total_tokens": 1})
        return LLMReply(json.dumps(self.kids), "fake", "m", {"total_tokens": 1})


def test_attack_drops_invented_names_and_clamps_scores():
    v, tokens, errors = im.attack(Scripted([], score=99), [good("a_idea"), good("b_idea")], batch=1)
    assert set(v) == {"a_idea", "b_idea"} and v["a_idea"]["survival"] == 10 and tokens == 2 and errors == []


def test_attack_treats_a_bad_score_as_zero():
    class Bad:
        def complete(self, system, user, search=False):
            return LLMReply('[{"name": "a_idea", "survival": "high"}]', "fake", "m", {})
    assert im.attack(Bad(), [good("a_idea")])[0]["a_idea"]["survival"] == 0


def test_tandem_screens_offspring_passes_notes_and_keeps_every_parent():
    kids = [good("new_cross"), good("old_parent"), good("kimchi_rel"), good("dirty_kid", signal="spoof it")]
    c = Scripted(kids)
    out = im.tandem(c, {"queue": [good("old_parent")], "rejected": [], "total_tokens": 5}, n_breed=4, notes="look at exits", tried=["kimchi_rel"])
    assert {q["name"] for q in out["queue"]} == {"old_parent", "new_cross"}
    assert {r["name"] for r in out["rejected"]} == {"old_parent", "kimchi_rel", "dirty_kid"}
    assert all(q["review"]["survival"] == 7 for q in out["queue"])
    assert any("look at exits" in u for s, u in c.sent if s == im.BREED_SYSTEM)
    assert out["status"] == "unregistered, not trials" and out["total_tokens"] > 5


def test_a_low_review_never_removes_an_idea():
    out = im.tandem(Scripted([], score=0), {"queue": [good("low_score")], "rejected": []}, n_breed=0, tried=[])
    assert [q["name"] for q in out["queue"]] == ["low_score"]


def test_tandem_survives_a_failing_reviewer():
    out = im.tandem(Fake(LLMError("abliteration: HTTP 500")), {"queue": [good("kept_idea")], "rejected": []}, n_breed=0, tried=[])
    assert out["queue"][0]["name"] == "kept_idea" and out["queue"][0]["review"] is None and "HTTP 500" in out["errors"]["tandem"][0]


def test_main_without_key_sends_nothing(monkeypatch, capsys):
    monkeypatch.delenv("ABLITERATION_API_KEY", raising=False)
    monkeypatch.setattr(im, "KEY_FILE", im.ROOT / "state" / "app" / "no_such_key_file")      # the owner's real key file is not read here
    monkeypatch.setattr(im, "AbliterationClient", lambda *a, **k: pytest.fail("client built without a key"))
    assert im.main([]) == 2


def test_mill_adds_no_trial():
    from apex import hl_edge
    before = hl_edge.FIRM_TRIALS
    im.mill(Fake("[" + json.dumps(good()) + "]"), lenses=["mechanism"], tried=[])
    assert hl_edge.FIRM_TRIALS == before
    assert "hl_edge" not in open(im.__file__, encoding="utf-8").read()
