import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import builder  # noqa: E402
import config  # noqa: E402
import quality  # noqa: E402
import render  # noqa: E402
import store  # noqa: E402


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "ROOT", tmp_path / "data")
    monkeypatch.setattr(render, "OUT", tmp_path / "site")
    monkeypatch.setattr(config, "DEMO", True)
    monkeypatch.setattr(config, "CLOUDFLARE_ANALYTICS_TOKEN", "")
    return tmp_path


def venue(name="Pelican Grill", nights="Thu-Sat 6-9pm", source="https://pelicangrill.example/music"):
    return {"name": name, "facts": {"music_nights": nights, "tags": ["waterfront"]}, "source": source,
            "website": "https://pelicangrill.example/", "phone": "941-555-0100"}


def test_only_schedules_from_the_venues_own_site_count():
    assert quality.schedule_verified(venue())
    assert not quality.schedule_verified(venue(nights="unknown"))
    assert not quality.schedule_verified(venue(nights=""))
    assert not quality.schedule_verified(venue(source="https://www.yelp.com/biz/pelican"))
    assert not quality.schedule_verified(venue(source="https://www.swflmusic.com/venue/pelican"))
    assert not quality.schedule_verified(venue(source="pelicangrill"))


def test_topics_start_with_city_overviews_then_each_theme_everywhere():
    topics = builder.sync_topics([])
    assert [t["city"] for t in topics[:len(config.CITIES)]] == list(config.CITIES)
    assert all(t["title"].startswith("Live music in") for t in topics[:len(config.CITIES)])
    assert len(topics) == len(config.CITIES) * (1 + len(config.THEMES))
    assert builder.sync_topics(topics) == topics


def test_nightly_build_publishes_guides_and_venue_data(sandbox):
    results = builder.run()
    assert [r["action"] for r in results] == ["published"] * config.PAGES_PER_NIGHT
    render.build()
    page = store.pages()[0]
    html = (sandbox / "site" / page["slug"] / "index.html").read_text()
    bid = render.biz_id(page["records"][0]["name"])
    assert f'href="../go/{bid}/"' in html and f'href="../call/{bid}/"' in html
    assert "class=card" in html and "data-day=\"tonight\"" in html and '"@type": "ItemList"' in html
    assert all("made-up tag" not in r["facts"]["tags"] for r in page["records"])
    venues = json.loads((sandbox / "site" / "venues.json").read_text())
    assert venues and {"name", "city", "facts", "checked", "source"} <= set(venues[0])
    assert "Disallow: /go/" in (sandbox / "site" / "robots.txt").read_text()
    sitemap = (sandbox / "site" / "sitemap.xml").read_text()
    assert "/go/" not in sitemap and "/for-venues/</loc>" in sitemap
    index = (sandbox / "site" / "index.html").read_text()
    assert f'id="{render.biz_id(page["city"])}"' in index and "class=card" in index
    assert f'href="go/{bid}/"' in index  # home-page cards link from the site root


def test_unconfirmed_venues_are_dropped_before_publishing(sandbox, monkeypatch):
    good = [venue(f"V{i}") for i in range(5)]
    bad = venue("Gone Bar", source="https://www.tripadvisor.com/x")
    monkeypatch.setattr(builder.llm, "ask_json", lambda *a, **k: ({"description": "d", "records": good + [bad]}, []))
    monkeypatch.setattr(builder.llm, "ask", lambda *a, **k: ("word " * 400, []))
    page = builder.make_page("Jazz dinner spots in Venice, FL", "Venice")
    assert [r["name"] for r in page["records"]] == [f"V{i}" for i in range(5)]
    assert all(r["checked"] == builder.today() for r in page["records"])


def test_stale_page_is_rechecked_and_failed_recheck_waits_a_week(sandbox, monkeypatch):
    builder.run()
    page = store.pages()[0]
    page["updated"] = "2000-01-01"
    store.save(f"pages/{page['slug']}.json", page)
    assert builder.stale_page(store.pages())["slug"] == page["slug"]
    monkeypatch.setattr(builder, "make_page", lambda *a, **k: {**page, "records": []})
    assert builder.refresh_once()["action"] == "rejected"
    assert store.load(f"pages/{page['slug']}.json")["records"]  # old page kept
    assert builder.stale_page(store.pages()) is None


def test_ranking_language_is_blocked():
    page = {"slug": "x", "records": [venue(f"V{i}") for i in range(5)], "body_md": "word " * 400}
    assert quality.check(page, []) == []
    assert any("neutral" in f for f in quality.check({**page, "body_md": page["body_md"] + " our pick"}, []))


def test_info_pages(sandbox):
    render.build()
    for slug in ("about", "contact", "privacy", "for-venues"):
        assert (sandbox / "site" / slug / "index.html").exists()
    assert "mailto:hello@nightset.org?subject=Remove%20my%20venue" in (sandbox / "site" / "contact" / "index.html").read_text()


def test_schedule_text_becomes_days():
    assert render.days_of("Thurs-Sun 6-9pm") == ["thu", "fri", "sat", "sun"]
    assert render.days_of("Tuesdays 7pm; Fri & Sat 8pm") == ["tue", "fri", "sat"]
    assert render.days_of("Live music nightly") == render.DAYS
    assert render.days_of("Sunset sessions on Saturday") == ["sat"]
    assert render.days_of("monthly jazz") == []
    assert render.short("dueling pianos (rock to hits, requests), jam night", 2) == ["dueling pianos", "jam night"]


def test_model_at_capacity_is_retried(monkeypatch):
    import llm
    monkeypatch.setattr(config, "DEMO", False)
    monkeypatch.setattr(config, "XAI_API_KEY", "k")
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    busy = {"type": "error", "message": "The model is currently at capacity due to high demand. Please try again in a few minutes"}
    ok = {"type": "response.output_text.delta", "delta": "ok"}
    replies = [[busy], [ok]]

    class Stream:
        def __init__(self, events):
            self.lines = [f"data: {json.dumps(e)}\n".encode() for e in events] + [b"data: [DONE]\n"]
        def __enter__(self):
            return iter(self.lines)
        def __exit__(self, *a):
            return False
    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda req, timeout: Stream(replies.pop(0)))
    assert llm.ask("hi") == ("ok", [])
    assert replies == []


def test_hidden_cards_really_hide_and_vibes_include_setting_and_cover(sandbox):
    assert "[hidden]{display:none!important}" in render.CSS  # .card{display:flex} must not override it
    r = {"name": "X", "facts": {"tags": ["date night"], "setting": "Waterfront, mixed", "cover": "Free"}}
    assert render.vibe_tags(r) == ["date night", "waterfront", "outdoor seating", "no cover"]
    assert render.vibe_tags({"name": "Y", "facts": {"setting": "indoor", "cover": "$10"}}) == []
    html = render.venue_card({**r, "source": "https://x.example/music"})
    assert 'data-tags="date-night waterfront outdoor-seating no-cover"' in html


def test_failed_run_sends_a_telegram_alert():
    import llm
    import nightset
    msg = nightset.failure_alert("build", llm.LLMError("xAI API 403: ... used all available credits"))
    assert msg.startswith("🚨 Nightset build failed:") and "console.x.ai" in msg


def test_reasoning_is_low_and_dropped_if_xai_rejects_it(monkeypatch):
    import io
    import urllib.error
    import llm
    monkeypatch.setattr(config, "DEMO", False)
    monkeypatch.setattr(config, "XAI_API_KEY", "k")
    monkeypatch.setattr(config, "REASONING_EFFORT", "low")
    sent = []

    class Stream:
        def __enter__(self):
            return iter([b"data: " + json.dumps({"type": "response.output_text.delta", "delta": "ok"}).encode() + b"\n"])

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        body = json.loads(req.data)
        sent.append(body.get("reasoning"))
        if len(sent) == 1:
            raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(b"unknown field: reasoning"))
        return Stream()
    monkeypatch.setattr(llm.urllib.request, "urlopen", urlopen)
    assert llm.ask("hi") == ("ok", [])
    assert sent == [{"effort": "low"}, None]  # asked for low, then retried without it


def test_research_asks_for_at_most_max_records():
    import builder
    assert "{max_n}" in builder.RESEARCH_PROMPT and config.MAX_RECORDS == 7


def test_telegram_failure_never_breaks_a_run(monkeypatch, capsys):
    import io
    import urllib.error
    import telegram
    monkeypatch.setattr(config, "TELEGRAM_TOKEN", "t")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(config, "DEMO", False)

    def urlopen(url, data=None, timeout=None):
        raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(
            b'{"ok":false,"error_code":403,"description":"Forbidden: bot was blocked by the user"}'))
    monkeypatch.setattr(telegram.urllib.request, "urlopen", urlopen)
    telegram.send("🎶 Nightset published: X")  # must not raise
    assert "bot was blocked by the user" in capsys.readouterr().out
