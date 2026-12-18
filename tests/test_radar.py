from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import unittest
from unittest import mock

from scripts import radar


NOW = dt.datetime(2026, 12, 18, 1, 0, tzinfo=dt.timezone.utc)
CATEGORIES = [
    "大模型与前沿动态",
    "AI 编程与开发工具",
    "开源模型与工具",
    "论文研究",
    "AI 产品与应用",
    "行业动态与融资",
]


def make_candidate(
    index: int,
    *,
    source: str = "Test Source",
    source_type: str = "官方",
    category: str = "大模型与前沿动态",
    age_hours: float = 2,
    weight: int = 90,
    lang: str = "en",
    title: str | None = None,
    url: str | None = None,
    summary: str = "A test summary about a new AI model.",
) -> radar.Candidate:
    return radar.Candidate(
        title=title or f"Test AI launch number {index}",
        url=url or f"https://example.com/news/{index}",
        summary=summary,
        published_at=NOW - dt.timedelta(hours=age_hours),
        source=source,
        source_type=source_type,
        category_hint=category,
        lang=lang,
        weight=weight,
    )


class FeedParsingTests(unittest.TestCase):
    def test_parse_rss_items_with_cdata_and_html(self) -> None:
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
          <channel><title>Example</title>
            <item>
              <title><![CDATA[OpenAI launches a new model]]></title>
              <link>https://example.com/post?utm_source=rss</link>
              <description><![CDATA[<p>Hello <b>AI</b> world.</p>]]></description>
              <pubDate>Thu, 17 Dec 2026 20:00:00 GMT</pubDate>
            </item>
          </channel>
        </rss>"""
        source = {
            "name": "Example",
            "url": "https://example.com/feed.xml",
            "source_type": "媒体",
            "category_hint": "AI 产品与应用",
            "weight": 70,
            "max_items": 10,
            "lang": "en",
            "ai_filter": True,
        }
        items = radar.parse_feed_entries(xml, source)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "OpenAI launches a new model")
        self.assertEqual(items[0].summary, "Hello AI world.")
        self.assertEqual(items[0].published_at, dt.datetime(2026, 12, 17, 20, 0, tzinfo=dt.timezone.utc))

    def test_parse_atom_links_and_updates(self) -> None:
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Example Atom</title>
          <entry>
            <title>AI coding agent update</title>
            <link rel="alternate" href="https://example.com/atom-post"/>
            <summary>Short summary.</summary>
            <updated>2026-12-17T22:15:00Z</updated>
          </entry>
        </feed>"""
        source = {
            "name": "Atom",
            "url": "https://example.com/feed.xml",
            "source_type": "官方",
            "category_hint": "AI 编程与开发工具",
            "weight": 90,
            "max_items": 10,
            "lang": "en",
            "ai_filter": False,
        }
        items = radar.parse_feed_entries(xml, source)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://example.com/atom-post")
        self.assertEqual(items[0].published_at, dt.datetime(2026, 12, 17, 22, 15, tzinfo=dt.timezone.utc))

    def test_clean_summary_removes_feed_boilerplate(self) -> None:
        self.assertEqual(radar.clean_summary("<div>点击查看原文&gt;</div>"), "")
        self.assertEqual(radar.clean_summary("A useful summary. Read more"), "A useful summary. Read more")


class CurationTests(unittest.TestCase):
    def test_deduplicate_prefers_higher_weight_source(self) -> None:
        media = make_candidate(
            1,
            source="Media",
            source_type="媒体",
            weight=70,
            title="OpenAI launches a brand new reasoning model",
            url="https://media.example/story",
        )
        official = make_candidate(
            1,
            source="OpenAI",
            source_type="官方",
            weight=100,
            title="OpenAI launches a brand new reasoning model",
            url="https://openai.example/news",
        )
        result = radar.deduplicate([media, official])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].source, "OpenAI")

    def test_rank_and_fallback_selection_cover_categories(self) -> None:
        candidates = []
        for index, category in enumerate(CATEGORIES):
            for j in range(3):
                candidates.append(
                    make_candidate(
                        index * 10 + j,
                        source=f"Source {index}-{j}",
                        source_type="官方" if j == 0 else "媒体",
                        category=category,
                        weight=100 - j * 5,
                        title=f"AI launch {category} release number {index}-{j}",
                    )
                )
        ranked = radar.rank_candidates(candidates, NOW)
        selected = radar.select_fallback(ranked, CATEGORIES, max_items=10)
        selected_categories = {item.category_hint for item in selected}
        self.assertEqual(selected_categories, set(CATEGORIES))
        self.assertLessEqual(len(selected), 10)
        counts = {}
        for item in selected:
            counts[item.source] = counts.get(item.source, 0) + 1
        self.assertLessEqual(max(counts.values()), 2)

    def test_shortlist_assigns_stable_candidate_ids(self) -> None:
        candidates = radar.rank_candidates(
            [
                make_candidate(1, category="论文研究", source_type="论文"),
                make_candidate(2, category="大模型与前沿动态", source_type="官方"),
                make_candidate(3, category="行业动态与融资", source_type="媒体"),
            ],
            NOW,
        )
        shortlist = radar.build_shortlist(candidates, CATEGORIES)
        self.assertEqual([item.cid for item in shortlist], ["C01", "C02", "C03"])


class BriefTests(unittest.TestCase):
    @mock.patch("scripts.radar.translate_text")
    def test_fallback_brief_translates_english_and_keeps_source_fields(self, translate: mock.Mock) -> None:
        translate.side_effect = lambda text: f"中文：{text}"
        candidate = make_candidate(1)
        brief = radar.fallback_brief([candidate], CATEGORIES, 30, "test")
        item = brief["items"][0]
        self.assertTrue(item["title_zh"].startswith("中文："))
        self.assertTrue(item["summary_zh"].startswith("中文："))
        self.assertEqual(item["source_name"], "Test Source")
        self.assertEqual(item["url"], candidate.url)
        self.assertEqual(item["status"], "官方确认")
        self.assertEqual(brief["mode"], "fallback")

    def test_llm_brief_validates_ids_and_uses_source_urls(self) -> None:
        candidate_a = make_candidate(1, source="OpenAI News", source_type="官方")
        candidate_a.cid = "C01"
        candidate_b = make_candidate(
            2,
            source="arXiv cs.AI",
            source_type="论文",
            category="论文研究",
            weight=84,
        )
        candidate_b.cid = "C02"
        fake_json = json.dumps(
            {
                "overview": "今天重点关注新模型和一篇论文。",
                "items": [
                    {
                        "candidate_id": "C01",
                        "category": "大模型与前沿动态",
                        "title_zh": "OpenAI 发布新模型",
                        "summary_zh": "OpenAI 发布了一个新模型。它值得关注，因为提升了推理能力。",
                        "importance": 5,
                    },
                    {
                        "candidate_id": "C02",
                        "category": "论文研究",
                        "title_zh": "一篇新论文",
                        "summary_zh": "论文提出了一种新方法。它可能降低训练成本。",
                        "importance": 4,
                    },
                    {
                        "candidate_id": "C99",
                        "category": "论文研究",
                        "title_zh": "不存在的候选",
                        "summary_zh": "必须被丢弃",
                        "importance": 5,
                    },
                ],
            },
            ensure_ascii=False,
        )
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=False), mock.patch(
            "scripts.radar.call_gemini", return_value=(fake_json, "Gemini / test")
        ):
            brief = radar.llm_brief([candidate_a, candidate_b], CATEGORIES, NOW, 12, 30)
        self.assertEqual(brief["mode"], "llm")
        self.assertEqual(len(brief["items"]), 2)
        self.assertEqual(brief["items"][0]["url"], candidate_a.url)
        self.assertEqual(brief["items"][1]["url"], candidate_b.url)
        self.assertNotIn("不存在的候选", json.dumps(brief, ensure_ascii=False))


class RenderingAndFeishuTests(unittest.TestCase):
    def test_feishu_signature_matches_documented_hmac_algorithm(self) -> None:
        timestamp = "1797570000"
        secret = "demo-secret"
        expected = base64.b64encode(
            hmac.new(f"{timestamp}\n{secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(radar.feishu_signature(timestamp, secret), expected)

    def test_feishu_payload_has_card_and_optional_signature(self) -> None:
        payload = radar.build_feishu_card_payload(
            "AI 技术日报 · 2026-12-18",
            "**今日概览**\n测试内容",
            secret="demo-secret",
            timestamp="1797570000",
        )
        self.assertEqual(payload["msg_type"], "interactive")
        self.assertEqual(payload["card"]["header"]["title"]["content"], "AI 技术日报 · 2026-12-18")
        self.assertEqual(payload["timestamp"], "1797570000")
        self.assertIn("sign", payload)
        unsigned = radar.build_feishu_card_payload("title", "body")
        self.assertNotIn("timestamp", unsigned)
        self.assertNotIn("sign", unsigned)

    def test_card_markdown_contains_links_translation_footer_and_stays_compact(self) -> None:
        items = []
        for index in range(12):
            items.append(
                {
                    "category": CATEGORIES[index % len(CATEGORIES)],
                    "title_zh": f"第 {index + 1} 条：重要 AI 动态",
                    "title_original": "Important English title",
                    "summary_zh": "这是中文摘要。" * 45,
                    "status": "官方确认",
                    "source_name": "Example Source",
                    "url": f"https://example.com/article/{index}",
                    "published_at": (NOW - dt.timedelta(hours=index + 1)).isoformat(),
                    "importance": 4,
                }
            )
        brief = {
            "overview": "今日概览。",
            "items": items,
            "mode": "llm",
            "mode_label": "AI 编辑筛选（test）",
            "fallback_reason": "",
            "translation_failures": 0,
            "window_hours": 30,
            "categories": CATEGORIES,
        }
        markdown = radar.render_feishu_markdown(brief, NOW)
        self.assertIn("[第 1 条：重要 AI 动态](https://example.com/article/0)", markdown)
        self.assertIn("AI 编辑筛选与中文翻译", markdown)
        self.assertLess(len(markdown), 20000)
        archive = radar.render_archive(brief, NOW)
        self.assertIn("# AI 技术日报 · 2026-12-18", archive)
        self.assertIn("原题：Important English title", archive)

    def test_send_feishu_rejects_nonzero_code(self) -> None:
        with mock.patch(
            "scripts.radar.http_post_json",
            return_value=(200, b'{"code":19021,"msg":"sign match fail"}', {}),
        ):
            with self.assertRaisesRegex(RuntimeError, "19021"):
                radar.send_feishu_card("https://example.invalid/hook", "title", "body")


class CompatibleProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = {
            "LLM_API_KEY": "test-key",
            "LLM_BASE_URL": "https://llm.example/v1",
            "LLM_MODEL": "test-model",
        }

    def test_empty_json_mode_response_retries_without_response_format(self) -> None:
        empty = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": ""},
                }
            ]
        }
        good = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": [{"type": "output_text", "text": '{"overview":"ok","items":[]}'}]
                    },
                }
            ]
        }
        responses = [
            (200, json.dumps(empty).encode(), {}),
            (200, json.dumps(good).encode(), {}),
        ]
        with mock.patch.dict("os.environ", self.env, clear=False), mock.patch(
            "scripts.radar.http_post_json", side_effect=responses
        ) as post:
            text, provider = radar.call_openai_compatible("system", "user")
        self.assertIn('"overview"', text)
        self.assertEqual(provider, "OpenAI-compatible / test-model")
        self.assertEqual(post.call_count, 2)
        first_payload = post.call_args_list[0].args[1]
        second_payload = post.call_args_list[1].args[1]
        self.assertIn("response_format", first_payload)
        self.assertNotIn("response_format", second_payload)

    def test_compat_retries_unsupported_options_and_limits(self) -> None:
        responses = [
            (400, b'{"error":"response_format is not supported"}', {}),
            (400, b'{"error":"max_tokens must be less than or equal to 2048"}', {}),
            (
                200,
                b'{"choices":[{"finish_reason":"stop","message":{"content":"{\\"overview\\":\\"ok\\",\\"items\\":[]}"}}]}',
                {},
            ),
        ]
        with mock.patch.dict("os.environ", self.env, clear=False), mock.patch(
            "scripts.radar.http_post_json", side_effect=responses
        ) as post:
            text, _ = radar.call_openai_compatible("system", "user")
        self.assertIn("overview", text)
        final_payload = post.call_args_list[-1].args[1]
        self.assertEqual(final_payload["max_tokens"], 2048)
        self.assertNotIn("response_format", final_payload)

    def test_empty_length_limited_response_retries_with_larger_budget(self) -> None:
        limited = {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"role": "assistant", "content": "", "reasoning_content": "thinking"},
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 8192},
        }
        good = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '{"overview":"ok","items":[]}'},
                }
            ]
        }
        responses = [
            (200, json.dumps(limited).encode(), {}),
            (200, json.dumps(limited).encode(), {}),
            (200, json.dumps(good).encode(), {}),
        ]
        with mock.patch.dict("os.environ", self.env, clear=False), mock.patch(
            "scripts.radar.http_post_json", side_effect=responses
        ) as post:
            text, _ = radar.call_openai_compatible("system", "user")
        self.assertIn("overview", text)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(post.call_args_list[2].args[1]["max_tokens"], 16384)
        self.assertNotIn("response_format", post.call_args_list[2].args[1])

    def test_reasoning_field_json_is_accepted_only_when_shape_matches(self) -> None:
        response = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": None,
                        "reasoning_content": 'Final answer: {"overview":"ok","items":[]}',
                    },
                }
            ]
        }
        with mock.patch.dict("os.environ", self.env, clear=False), mock.patch(
            "scripts.radar.http_post_json",
            return_value=(200, json.dumps(response).encode(), {}),
        ) as post:
            text, _ = radar.call_openai_compatible("system", "user")
        self.assertIn('"overview"', text)
        self.assertEqual(post.call_count, 1)

    def test_empty_response_error_reports_safe_diagnostics(self) -> None:
        response = {
            "choices": [
                {
                    "finish_reason": "content_filter",
                    "message": {"role": "assistant", "content": None},
                }
            ],
            "usage": {"prompt_tokens": 123, "completion_tokens": 0},
        }
        with mock.patch.dict("os.environ", self.env, clear=False), mock.patch(
            "scripts.radar.http_post_json",
            return_value=(200, json.dumps(response).encode(), {}),
        ) as post:
            with self.assertRaisesRegex(RuntimeError, "finish_reason") as caught:
                radar.call_openai_compatible("system", "user")
        self.assertEqual(post.call_count, 4)
        self.assertNotIn("test-key", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
