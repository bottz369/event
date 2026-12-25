#!/bin/bash
# verify.sh - コミット前必須ゲート。全チェック緑でないコミットは禁止。
set -e
echo "=== [1/2] py_compile: 全 .py ==="
git ls-files '*.py' | while read f; do
  python3 -m py_compile "$f" || exit 1
done
echo "COMPILE_OK"
echo "=== [2/2] pytest: スモーク + 回帰網 ==="
# ★AppTest を使うテストは先に並べる。tests/test_event_intake.py の
#   streamlit-free 検証が streamlit を import 不能にして再 import するため、
#   その後ろに置いた AppTest 系は st.cache_data の状態が壊れて落ちる。
python3 -m pytest tests/test_smoke_apptest.py tests/test_tt_editor_repro.py tests/test_flyer_scale_link.py tests/test_tab_state_pinning.py tests/test_unified_save.py tests/test_planned_artist_count_ui.py tests/test_selector_label.py tests/test_project_browser.py tests/test_event_format.py tests/test_timetable_pdf.py tests/test_timetable_excel.py tests/test_flyer_assets.py tests/test_assets_catalog.py tests/test_comingsoon.py tests/test_timetable_style.py tests/test_artist_preview.py tests/test_artist_crop.py tests/test_face_framing.py tests/test_image_studio.py tests/test_free_flyer.py tests/test_free_flyer_ui.py tests/test_auto_production.py tests/test_production_update.py tests/test_production_templates.py tests/test_production_normalization.py tests/test_media_response.py tests/test_event_intake.py tests/test_timetable_engine.py tests/test_text_generator.py -v --disable-warnings
# Bot uses its own dependency runtime (FastAPI / Starlette differs from Streamlit).
if [ -n "${BOT_TEST_PYTHON:-}" ]; then
  "$BOT_TEST_PYTHON" -m pytest tests/test_bot_free_flyer.py tests/test_bot_artist_crop.py tests/test_bot_comingsoon.py tests/test_bot_line.py tests/test_bot_flow.py tests/test_bot_intake.py tests/test_bot_api.py tests/test_bot_auto_production.py -q --disable-warnings
fi
python3 -m pytest tests/test_production_chat.py tests/test_production_chat_render.py -q --disable-warnings
if [ -n "${BOT_TEST_PYTHON:-}" ]; then
  "$BOT_TEST_PYTHON" -m pytest tests/test_bot_production_chat.py -q --disable-warnings
  "$BOT_TEST_PYTHON" -m pytest checks/test_artist_automation.py checks/test_artist_evidence.py -q --disable-warnings
  "$BOT_TEST_PYTHON" -m pytest checks/test_artist_source_scope.py checks/test_artist_boundaries.py checks/test_artist_pipeline.py checks/test_render_resolution.py checks/test_preview_provenance.py -q --disable-warnings
  "$BOT_TEST_PYTHON" -m pytest checks/test_photo_terms.py checks/test_artist_continuation.py checks/test_artist_storage.py checks/test_final_layout.py checks/test_delivery_guards.py -q --disable-warnings
  "$BOT_TEST_PYTHON" -m pytest checks/test_rights_qa3.py checks/test_fetch_qa3.py checks/test_concurrent_qa3.py -q --disable-warnings
  "$BOT_TEST_PYTHON" -m pytest checks/test_delivery_qa3.py checks/test_private_qa3.py -q --disable-warnings
  # Keep native rendering independent of the Bot tests' Streamlit import stubs.
  "$BOT_TEST_PYTHON" -m pytest checks/test_large_cast_qa3.py -q --disable-warnings
  if [ -n "${EVENT_APP_TEST_PG:-}" ]; then
    "$BOT_TEST_PYTHON" -m pytest checks/test_concurrent_pg_qa3.py -q --disable-warnings
    "$BOT_TEST_PYTHON" -m pytest checks/test_artist_pg_concurrency.py -q --disable-warnings
  fi
fi
python3 -m pytest tests/test_timetable_stage_events.py -q --disable-warnings
python3 -m pytest tests/test_timetable_venues.py -q --disable-warnings
python3 -m pytest tests/test_asset_fetch_failures.py -q --disable-warnings
if [ -n "${BOT_TEST_PYTHON:-}" ]; then
  "$BOT_TEST_PYTHON" -m pytest checks/test_unknown_qa4.py checks/test_publication_qa4.py checks/test_integrity_qa5.py checks/test_integrity_qa6.py checks/test_integrity_qa7.py checks/test_integrity_qa8.py checks/test_integrity_qa9.py checks/test_integrity_qa10.py checks/test_integrity_qa11.py -q --disable-warnings
fi
echo "=== VERIFY_ALL_GREEN ==="
