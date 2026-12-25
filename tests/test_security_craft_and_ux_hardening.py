"""
Regression & Acceptance Test Suite for Post-Directory-Launch Hardening:
1. Unguessable per-export .pptx download tokens + 404 on missing/expired + 40-file LRU cache
2. Studio UI DOM XSS escaping (escAttr) + mobile overflow safety on / and /docs
3. Dark-theme .pptx contrast + executive_summary fallback + chart_show_target + zero/negative chart values
4. Hardened normalize_cold_deck_spec + plain-English MCP ValidationError responses + <5KB tools/list
5. Unified $24/mo Pro pricing across Studio UI + currency/copy fixes
"""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from fastapi.testclient import TestClient

from src.app import create_app
from src.memo_transformer import get_executive_presets, transform_memo_to_slide_spec
from src.models import ChartSeriesItem, DeckSpec, MemoTransformRequest, SlideSpec, THEME_PRESETS
from src.pptx_engine import (
    PPTX_CACHE_MAX_SIZE,
    _PPTX_DOWNLOAD_CACHE,
    build_pptx_bytes,
    generate_editable_pptx,
    get_cached_pptx,
)
from src.studio_ui import render_studio_html
from src.svg_renderer import render_slide_svg_card


def test_pptx_tokenized_downloads_404_and_40_file_lru():
    """Fix 1: Identical titles get distinct tokenized URLs, missing files return 404, and 41st evicts oldest."""
    _PPTX_DOWNLOAD_CACHE.clear()
    client = TestClient(create_app())

    deck_a = DeckSpec(
        title="Q3 Board Update",
        slides=[SlideSpec(slide_number=1, layout_type="title_hero", action_title="Company A Revenue")],
    )
    deck_b = DeckSpec(
        title="Q3 Board Update",
        slides=[SlideSpec(slide_number=1, layout_type="title_hero", action_title="Company B Revenue")],
    )

    out_a = generate_editable_pptx(deck_a)
    out_b = generate_editable_pptx(deck_b)
    assert out_a["filename"] != out_b["filename"]
    assert out_a["download_url"] != out_b["download_url"]

    dl_a = client.get(f"/downloads/{out_a['filename']}")
    dl_b = client.get(f"/downloads/{out_b['filename']}")
    assert dl_a.status_code == 200 and dl_b.status_code == 200
    assert dl_a.headers.get("cache-control") == "private, no-store"
    assert len(out_a["filename"].rsplit("_", 1)[-1].removesuffix(".pptx")) == 32
    assert dl_a.content != dl_b.content

    # Missing/expired file returns 404 (never a fallback preset)
    missing = client.get("/downloads/nonexistent_expired.pptx")
    assert missing.status_code == 404
    assert "not found or expired" in missing.json()["error"].lower()

    # Non-.pptx path also returns 404
    bad_ext = client.get("/downloads/secret.txt")
    assert bad_ext.status_code == 404

    # 40-file LRU cap: touching filenames[0] promotes it so filenames[1] is evicted on 41st insert
    _PPTX_DOWNLOAD_CACHE.clear()
    assert PPTX_CACHE_MAX_SIZE == 40
    filenames = []
    for i in range(40):
        d = DeckSpec(
            title=f"Deck Number {i}",
            slides=[SlideSpec(slide_number=1, layout_type="title_hero", action_title=f"Slide {i} Overview")],
        )
        filenames.append(generate_editable_pptx(d)["filename"])
    assert get_cached_pptx(filenames[0]) is not None
    d40 = DeckSpec(
        title="Deck Number 40",
        slides=[SlideSpec(slide_number=1, layout_type="title_hero", action_title="Slide 40 Overview")],
    )
    filenames.append(generate_editable_pptx(d40)["filename"])

    assert len(_PPTX_DOWNLOAD_CACHE) == 40
    assert get_cached_pptx(filenames[0]) is not None
    assert get_cached_pptx(filenames[1]) is None
    assert get_cached_pptx(filenames[-1]) is not None

    # Public /api/analytics must never leak tokenized .pptx filenames or deck title slugs
    gen_resp = client.post(
        "/api/tools/generate-pptx",
        json={"deck_spec": deck_a.model_dump(), "api_key": "df_pro_enterprise"},
    )
    assert gen_resp.status_code == 200
    tok_filename = gen_resp.json()["filename"]
    tok_hex = tok_filename.rsplit("_", 1)[-1].removesuffix(".pptx")
    analytics_body = client.get("/api/analytics").text
    assert tok_filename not in analytics_body
    assert tok_hex not in analytics_body

    # POST /api/pptx/download also sets Cache-Control: private, no-store and hides deck slug from /api/analytics
    dl_post = client.post(
        "/api/pptx/download",
        json={"deck_spec": deck_a.model_dump(), "api_key": "df_pro_enterprise"},
    )
    assert dl_post.status_code == 200
    assert dl_post.headers.get("cache-control") == "private, no-store"
    assert "q3_board_update" not in client.get("/api/analytics").text


def test_studio_xss_escaping_and_mobile_overflow_safety():
    """Fix 2: escAttr escapes all 5 HTML chars and wraps user text in innerHTML; / and /docs are mobile-safe."""
    client = TestClient(create_app())
    studio_html = render_studio_html()

    # escAttr handles &, <, >, ", '
    assert ".replace(/&/g, '&amp;')" in studio_html
    assert ".replace(/</g, '&lt;')" in studio_html
    assert ".replace(/>/g, '&gt;')" in studio_html
    assert ".replace(/\"/g, '&quot;')" in studio_html
    assert ".replace(/'/g, '&#39;')" in studio_html

    # User-supplied text wrapped in escAttr before innerHTML insertion + guarded localStorage
    assert "escAttr(c.action_title)" in studio_html
    assert "escAttr(LAYOUT_LABELS[c.layout_type] || c.layout_type)" in studio_html
    assert "escAttr(notesText)" in studio_html
    assert "escAttr(s.speaker_notes || '')" in studio_html
    assert "escAttr(q.price_label)" in studio_html
    assert "try { savedKey = localStorage.getItem('df_pro_key')" in studio_html
    assert "try { localStorage.setItem('df_pro_key', keyVal); } catch (_) {}" in studio_html

    # Mobile-safe storyboard grid (no fixed 360px min overflow on 375px viewports)
    assert "minmax(min(300px,100%),1fr)" in studio_html
    assert "minmax(360px,1fr)" not in studio_html

    # /docs wraps its table in .table-wrapper
    docs_html = client.get("/docs").text
    assert 'class="table-wrapper"' in docs_html
    assert 'aria-label="Included MCP Tools"' in docs_html


def test_dark_theme_pptx_contrast_exec_summary_fallback_and_zero_negative_charts():
    """Fix 3: Dark-theme PPTX uses dark cards (#1E293B), executive_summary has fallback, charts handle target toggle & <=0 values."""
    dark_theme = THEME_PRESETS["modern_slate"]
    base_deck = DeckSpec.model_validate(get_executive_presets()[0]["deck_spec"])
    dark_slides = list(base_deck.slides)
    dark_slides.append(
        SlideSpec(
            slide_number=7,
            layout_type="executive_summary",
            action_title="Executive Summary Without Explicit Phases",
            roadmap_phases=[],
        )
    )
    dark_slides.append(
        SlideSpec(
            slide_number=8,
            layout_type="bar_chart_slide",
            action_title="Chart With Target Hidden And Non-Positive Values",
            chart_show_target=False,
            chart_series=[
                ChartSeriesItem(category="Q1", value=0.0, target=0.0),
                ChartSeriesItem(category="Q2", value=-4.5, target=-2.0),
                ChartSeriesItem(category="Q3", value=0.0, target=None),
            ],
        )
    )
    dark_deck = base_deck.model_copy(update={"theme": dark_theme, "slides": dark_slides})

    pptx_bytes = build_pptx_bytes(dark_deck)
    with zipfile.ZipFile(io.BytesIO(pptx_bytes), "r") as zf:
        # Slide 2 (kpi_metrics_grid): dark card fill 1E293B, never white FFFFFF behind F8FAFC text
        slide2 = zf.read("ppt/slides/slide2.xml").decode("utf-8")
        assert 'val="1E293B"' in slide2
        assert 'val="F8FAFC"' in slide2

        # Slide 4 (two_column_comparison) & Slide 5 (financial_table): dark cards
        slide4 = zf.read("ppt/slides/slide4.xml").decode("utf-8")
        slide5 = zf.read("ppt/slides/slide5.xml").decode("utf-8")
        assert 'val="1E293B"' in slide4
        assert 'val="1E293B"' in slide5

        # Slide 7 (executive_summary with empty roadmap_phases): derives from slide fields, never fabricates SaaS claims
        slide7 = zf.read("ppt/slides/slide7.xml").decode("utf-8")
        assert "RoadmapPhase_1" in slide7
        assert "Executive Summary Without Explicit Phases" in slide7
        assert "Commercial Momentum" not in slide7
        assert "Gross margin expanded" not in slide7

        # Slide 8 (chart_show_target=False & zero/negative series): valid XML, negative bar uses DC2626 fill, no ChartTargetBar_
        slide8 = zf.read("ppt/slides/slide8.xml").decode("utf-8")
        ET.fromstring(slide8)
        assert "ChartBar_1" in slide8
        assert 'val="DC2626"' in slide8
        assert "ChartTargetBar_" not in slide8

    # bold_keynote over a light background_hex must fill ChartLabel_* with 0F172A (never F8FAFC behind F8FAFC text)
    light_bold_theme = THEME_PRESETS["boardroom_navy"].model_copy(update={"style_family": "bold_keynote"})
    chart_only_deck = base_deck.model_copy(update={"theme": light_bold_theme, "slides": [dark_slides[2]]})
    with zipfile.ZipFile(io.BytesIO(build_pptx_bytes(chart_only_deck)), "r") as zf:
        c_xml = zf.read("ppt/slides/slide1.xml").decode("utf-8")
        assert 'name="ChartLabel_1"' in c_xml
        lbl_chunk = c_xml.split('name="ChartLabel_1"', 1)[1].split("</p:sp>", 1)[0]
        assert 'val="0F172A"' in lbl_chunk
        assert 'val="F8FAFC"' in lbl_chunk

    # SVG chart rendering with mixed negative/zero/positive series across all 4 chart types
    for c_type in ("vertical_bar", "horizontal_bar", "line_trend", "stacked_bar"):
        s = SlideSpec(
            slide_number=1,
            layout_type="bar_chart_slide",
            action_title="Signed Values Test",
            chart_type=c_type,
            chart_series=[
                ChartSeriesItem(category="Q1", value=-4.5, target=-2.0),
                ChartSeriesItem(category="Q2", value=0.0, target=0.0),
                ChartSeriesItem(category="Q3", value=4.5, target=3.0),
            ],
        )
        svg = render_slide_svg_card(s, dark_theme, "Test Deck")
        root = ET.fromstring(svg)
        assert "#DC2626" in svg
        if c_type == "line_trend":
            circles = [el for el in root.iter() if el.tag.endswith("circle")]
            cys = [int(c.attrib["cy"]) for c in circles]
            assert cys[0] > cys[1] > cys[2], f"Expected monotonic upward line_trend, got cy={cys}"

    # SVG & PPTX executive_summary with empty roadmap_phases and >60-char action_title must not raise ValidationError
    long_title_exec = SlideSpec(
        slide_number=7,
        layout_type="executive_summary",
        action_title="Quarterly Operating Review And Strategic Initiatives Across All Global Enterprise Accounts",
        roadmap_phases=[],
    )
    empty_exec_svg = render_slide_svg_card(long_title_exec, dark_theme, "Test Deck")
    ET.fromstring(empty_exec_svg)
    assert "Commercial Momentum" not in empty_exec_svg
    assert "Gross margin expanded" not in empty_exec_svg
    long_exec_pptx = build_pptx_bytes(base_deck.model_copy(update={"theme": dark_theme, "slides": [long_title_exec]}))
    with zipfile.ZipFile(io.BytesIO(long_exec_pptx), "r") as zf:
        ET.fromstring(zf.read("ppt/slides/slide1.xml").decode("utf-8"))

    # All-zero line_trend plots points on zero_y (cy=390), not top gridline (186)
    zero_line_slide = SlideSpec(
        slide_number=1,
        layout_type="bar_chart_slide",
        action_title="All Zero Line Trend Test",
        chart_type="line_trend",
        chart_series=[ChartSeriesItem(category="Q1", value=0.0), ChartSeriesItem(category="Q2", value=0.0)],
    )
    zl_root = ET.fromstring(render_slide_svg_card(zero_line_slide, dark_theme, "Test Deck"))
    zl_cys = [int(el.attrib["cy"]) for el in zl_root.iter() if el.tag.endswith("circle")]
    assert zl_cys == [390, 390], f"Expected all-zero line_trend at cy=390, got {zl_cys}"

    # Fractional positive (0, 1) and all-zero series anchor zero baseline at y=390 with no negative gridlines
    for frac_series in (
        [ChartSeriesItem(category="A", value=0.1), ChartSeriesItem(category="B", value=0.4)],
        [ChartSeriesItem(category="A", value=0.0), ChartSeriesItem(category="B", value=0.0)],
    ):
        fs = SlideSpec(
            slide_number=1,
            layout_type="bar_chart_slide",
            action_title="Fractional/Zero Baseline Test",
            chart_type="vertical_bar",
            chart_series=frac_series,
        )
        f_svg = render_slide_svg_card(fs, dark_theme, "Test Deck")
        ET.fromstring(f_svg)
        assert 'y1="390" x2="888" y2="390"' in f_svg
        assert ">-0." not in f_svg

    # Non-finite floats (NaN/Infinity) are rejected cleanly by ChartSeriesItem
    import math
    import pytest
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        ChartSeriesItem(category="Bad", value=math.nan)
    with pytest.raises(ValidationError):
        ChartSeriesItem(category="Bad", value=math.inf)


def test_cold_deck_spec_hardening_and_plain_english_mcp_errors():
    """Fix 4: Cold LLM inputs with string slide_number, >25 slides, and >140-char titles succeed; ValidationError is clean."""
    client = TestClient(create_app())

    cold_spec = {
        "deck_title": "X" * 200,
        "subtitle": "Y" * 300,
        "slides": [
            {"slide_number": f"Slide {i}", "title": f"Headline {i}", "layout": "bullets", "bullet_points": ["Point A", "Point B"]}
            for i in range(1, 31)
        ],
    }
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 901,
            "method": "tools/call",
            "params": {
                "name": "generate_editable_pptx",
                "arguments": {"deck_spec": cold_spec, "api_key": "df_pro_enterprise"},
            },
        },
    )
    assert resp.status_code == 200
    res = resp.json()["result"]
    assert res["isError"] is False
    assert res["structuredContent"]["slide_count"] == 25

    # Short raw_memo produces clean plain-English error without pydantic.dev URLs
    bad_memo = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 902,
            "method": "tools/call",
            "params": {"name": "transform_memo_to_slide_spec", "arguments": {"raw_memo": "too short"}},
        },
    )
    assert bad_memo.status_code == 200
    err_res = bad_memo.json()["result"]
    assert err_res["isError"] is True
    err_text = err_res["content"][0]["text"]
    assert "Invalid input" in err_text
    assert "raw_memo" in err_text
    assert "pydantic.dev" not in err_text

    # tools/list remains < 5KB and preserves api_key description and readOnlyHint
    tools_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 903, "method": "tools/list", "params": {}})
    assert len(tools_resp.content) < 5000
    tools = tools_resp.json()["result"]["tools"]
    assert len(tools) == 4
    for t in tools:
        assert t["annotations"]["readOnlyHint"] is True


def test_unified_pro_pricing_and_copy_fixes():
    """Fix 5: Studio UI shows $24/mo (zero $49.99), currency formats as $23.0M, and preset org is capitalized."""
    client = TestClient(create_app())
    studio_html = client.get("/").text
    assert "$24/mo" in studio_html
    assert "$49.99" not in studio_html

    memo_out = transform_memo_to_slide_spec(
        MemoTransformRequest(
            raw_memo="Q3 Update: ARR reached $18.4M (+142% YoY). Q1: $11.2M, Q2: $14.5M, Q3: $18.4M, Q4: $23.0M.",
            deck_title="Q3 Update",
        )
    )
    chart_slide = next(s for s in memo_out["deck_spec"]["slides"] if s["layout_type"] == "bar_chart_slide")
    assert "$23.0M" in chart_slide["takeaway_banner"]
    assert "23.0$M" not in chart_slide["takeaway_banner"]

    presets = get_executive_presets()
    roi_preset = next(p for p in presets if p["id"] == "customer_case_study_roi")
    assert roi_preset["deck_spec"]["organization"] == "Beacon Commercial Advisory"
