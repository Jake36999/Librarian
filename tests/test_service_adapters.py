"""L0 tests for the non-chat model service adapter registry."""
from __future__ import annotations

from datetime import date

import pytest

from resource_librarian.service_adapters import (
    MediaRequest,
    ServiceAdapterRegistry,
    ServiceContractError,
    binding,
    embedding_input,
    embedding_namespace,
    estimate_media_cost,
    music_request,
    ocr_request,
    parse_media_response,
    registry,
    tts_request,
    video_processing_request,
    video_request,
)


def test_bundled_service_cohort_covers_each_configurable_service_kind():
    records = registry().records
    assert {row.service for row in records} == {
        "ocr", "tts", "stt", "embeddings", "video", "music", "video_processing",
    }
    assert binding("ocr", "deepinfra", "Qwen/Qwen3.5-397B-A17B").reviewed
    assert binding("stt", "deepinfra", "Qwen/Qwen3-ASR-0.6B").reviewed
    assert binding("embeddings", "deepinfra", "BAAI/bge-m3").reviewed
    assert binding("music", "deepinfra", "ACE-Step/acestep-v15-xl-sft").reviewed
    assert binding("video", "deepinfra", "Lightricks/LTX-2.3-Fast").reviewed
    assert binding("video_processing", "deepinfra", "Lightricks/LTX-Reframe").reviewed


def test_bundled_pack_covers_all_44_live_deepinfra_media_models_and_deprecates_audio8():
    active = [
        r for r in registry().records
        if r.provider == "deepinfra" and r.status != "deprecated"
    ]
    by_service = {}
    for row in active:
        by_service.setdefault(row.service, []).append(row.model_id)
    assert len(by_service.get("tts", [])) == 12
    assert len(by_service.get("music", [])) == 1
    assert len(by_service.get("video", [])) == 21
    assert len(by_service.get("video_processing", [])) == 10
    assert binding("tts", "deepinfra", "Audio8/Audio8-TTS-Preview-0.6b").expectation is None


def test_tts_contract_is_exact_and_its_price_is_time_bounded():
    body, selected = tts_request("deepinfra", "hexgrad/Kokoro-82M", "Hello")
    assert body == {"text": "Hello", "output_format": "mp3", "preset_voice": "af_bella"}
    assert selected.expectation and selected.expectation.price_is_current(date(2026, 10, 23))
    assert not selected.expectation.price_is_current(date(2027, 1, 22))


def test_tts_request_honors_per_model_fields_and_max_input_chars():
    mimo_body, _ = tts_request("deepinfra", "XiaomiMiMo/MiMo-V2.5-tts", "Hello world")
    assert mimo_body["text"] == "Hello world"
    assert mimo_body["voice"] == "mimo_default"
    assert mimo_body["output_format"] == "mp3"
    assert "preset_voice" not in mimo_body

    orpheus_body, _ = tts_request("deepinfra", "canopylabs/orpheus-3b-0.1-ft", "Hi there")
    assert orpheus_body["input"] == "Hi there"
    assert orpheus_body["voice"] == "tara"
    assert orpheus_body["response_format"] == "mp3"

    csm_body, _ = tts_request("deepinfra", "sesame/csm-1b", "Quick turn.")
    assert csm_body["text"] == "Quick turn."
    assert csm_body["response_format"] == "mp3"
    with pytest.raises(ServiceContractError, match="max_input_chars"):
        tts_request("deepinfra", "sesame/csm-1b", "a" * 201)

    with pytest.raises(ServiceContractError, match="voice"):
        tts_request("deepinfra", "Qwen/Qwen3-TTS-VoiceDesign", "Design me")
    qwen_vd, _ = tts_request(
        "deepinfra", "Qwen/Qwen3-TTS-VoiceDesign", "Design me",
        voice="Warm British academic narrator",
    )
    assert qwen_vd == {
        "input": "Design me",
        "voice": "Warm British academic narrator",
        "response_format": "mp3",
    }

    inworld_body, _ = tts_request(
        "deepinfra", "inworld-ai/realtime-tts-2", "Timed line",
        extra={"return_timestamps": True, "speaking_rate": 1.05},
    )
    assert inworld_body["return_timestamps"] is True
    assert inworld_body["speaking_rate"] == 1.05
    with pytest.raises(ServiceContractError, match="disallowed"):
        tts_request("deepinfra", "inworld-ai/realtime-tts-2", "Hi", extra={"evil_param": 1})


def test_music_request_builds_validated_acestep_payload_and_estimates_cost():
    req, selected = music_request(
        "deepinfra", "ACE-Step/acestep-v15-xl-sft", "Minimal dark cello bed",
        params={"duration": 60, "instrumental": True, "bpm": 88},
    )
    assert isinstance(req, MediaRequest)
    assert req.content_type == "application/json"
    assert req.fields["prompt"] == "Minimal dark cello bed"
    assert req.fields["lyrics"] == ""
    assert req.fields["negative_prompt"] is None
    assert req.fields["response_format"] == "mp3"
    assert req.fields["instrumental"] is True
    assert req.fields["bpm"] == 88
    assert estimate_media_cost(selected, req.fields, today=date(2026, 12, 2)) == pytest.approx(0.06)

    with pytest.raises(ServiceContractError, match="disallowed"):
        music_request(
            "deepinfra", "ACE-Step/acestep-v15-xl-sft", "Test",
            params={"not_a_real_param": True},
        )


def test_video_request_distinguishes_multipart_and_json_providers():
    ltx_req, ltx_bind = video_request(
        "deepinfra", "Lightricks/LTX-2.3-Fast", "Slow push-in on chalkboard equations",
        params={"duration": 6, "resolution": "1280x720", "camera_motion": "dolly_in"},
    )
    assert ltx_req.content_type == "multipart/form-data"
    assert ltx_req.fields["camera_motion"] == "dolly_in"
    assert estimate_media_cost(ltx_bind, ltx_req.fields, today=date(2026, 12, 2)) == pytest.approx(0.18)

    with pytest.raises(ServiceContractError, match="image"):
        video_request("deepinfra", "Pixverse/Pixverse-6-I2V", "Animate still diagram")
    pix_req, _ = video_request(
        "deepinfra", "Pixverse/Pixverse-6-I2V", "Animate still diagram",
        params={"duration": 5, "quality": "720p", "generate_audio_switch": False},
        files={"image": "/tmp/diagram.png"},
    )
    assert pix_req.content_type == "multipart/form-data"
    assert pix_req.files == {"image": "/tmp/diagram.png"}

    fast_req, fast_bind = video_request(
        "deepinfra", "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers", "Abstract particle waves",
    )
    assert fast_req.content_type == "application/json"
    assert fast_req.fields["resolution"] == "720p"
    assert fast_req.fields["seconds"] == 5
    assert fast_req.fields["orientation"] == "landscape"
    assert estimate_media_cost(fast_bind, fast_req.fields, today=date(2026, 12, 2)) == pytest.approx(0.0225)
    fast_480, _ = video_request(
        "deepinfra", "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers", "Abstract waves",
        params={"resolution": "480p"},
    )
    assert estimate_media_cost(fast_bind, fast_480.fields, today=date(2026, 12, 2)) == pytest.approx(0.01125)

    seed_req, seed_bind = video_request(
        "deepinfra", "ByteDance/Seedance-2.5", "Opening hook shot",
        params={"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"},
    )
    assert seed_req.content_type == "application/json"
    assert estimate_media_cost(seed_bind, seed_req.fields, today=date(2026, 12, 2)) >= 1.25

    veo_req, veo_bind = video_request(
        "deepinfra", "google/veo-3.1-fast", "Historical observatory interior",
        params={"aspect_ratio": "16:9", "resolution": "720p"},
    )
    assert veo_req.content_type == "application/json"
    assert estimate_media_cost(veo_bind, veo_req.fields, today=date(2026, 12, 2)) >= 0.75


def test_video_processing_request_distinguishes_ltx_multipart_and_bria_json():
    ltx_req, ltx_bind = video_processing_request(
        "deepinfra", "Lightricks/LTX-Reframe", "/tmp/clip.mp4",
        params={"resolution": "1080x1920", "duration": 10},
    )
    assert ltx_req.content_type == "multipart/form-data"
    assert ltx_req.files == {"video": "/tmp/clip.mp4"}
    assert "duration" not in ltx_req.fields
    assert estimate_media_cost(ltx_bind, {"duration": 10, "resolution": "1080x1920"},
                               today=date(2026, 12, 2)) == pytest.approx(2.0)

    bria_req, bria_bind = video_processing_request(
        "deepinfra", "Bria/video_increase_resolution", "https://example.invalid/clip.mp4",
        params={"desired_increase": 2, "preserve_audio": True},
    )
    assert bria_req.content_type == "application/json"
    assert bria_req.fields["video"] == "https://example.invalid/clip.mp4"
    assert estimate_media_cost(bria_bind, {"duration": 10}, today=date(2026, 12, 2)) == pytest.approx(0.5)


def test_parse_media_response_handles_all_provider_envelopes():
    ltx_bind = binding("video", "deepinfra", "Lightricks/LTX-2.3-Fast")
    res = parse_media_response(ltx_bind, {
        "video_url": "https://cdn.example/out.mp4", "seed": 42,
        "request_id": "req-1", "inference_status": {"status": "succeeded", "cost": 0.18},
    })
    assert res.urls == ("https://cdn.example/out.mp4",) and res.seed == 42 and res.cost_usd == 0.18

    veo_bind = binding("video", "deepinfra", "google/veo-3.1-fast")
    veo_list = parse_media_response(veo_bind, {
        "status": "ok", "videos": ["https://cdn.example/v1.mp4", "https://cdn.example/v2.mp4"],
        "request_id": "req-2", "inference_status": {"cost": 1.2},
    })
    assert veo_list.urls == ("https://cdn.example/v1.mp4", "https://cdn.example/v2.mp4")
    veo_str = parse_media_response(veo_bind, {
        "status": "ok", "videos": "https://cdn.example/single.mp4",
        "inference_status": {"cost": 0.75},
    })
    assert veo_str.urls == ("https://cdn.example/single.mp4",)

    bria_bind = binding("video_processing", "deepinfra", "Bria/video_foreground_mask")
    bria_mask = parse_media_response(bria_bind, {
        "status": "COMPLETED", "video_url": None, "mask_url": "https://cdn.example/mask.mp4",
        "inference_status": {"cost": 0.7},
    })
    assert bria_mask.media_kind == "mask" and bria_mask.urls == ("https://cdn.example/mask.mp4",)
    with pytest.raises(ServiceContractError, match="ERROR"):
        parse_media_response(bria_bind, {"status": "ERROR", "video_url": None})

    music_bind = binding("music", "deepinfra", "ACE-Step/acestep-v15-xl-sft")
    music_res = parse_media_response(music_bind, {
        "audio": "SUQzBAAAAAA=", "output_format": "mp3", "duration_seconds": 60, "seed": 7,
        "inference_status": {"cost": 0.06},
    })
    assert music_res.audio_data == "SUQzBAAAAAA=" and music_res.duration_seconds == 60

    tts_bind = binding("tts", "deepinfra", "inworld-ai/realtime-tts-2")
    tts_res = parse_media_response(tts_bind, {
        "audio": "data:audio/mp3;base64,SUQz", "output_format": "mp3",
        "words": [{"id": 0, "start": 0.0, "end": 0.4, "text": "Hello"}],
        "inference_status": {"cost": 0.0002},
    })
    assert len(tts_res.words) == 1 and tts_res.words[0]["text"] == "Hello"


def test_estimate_media_cost_fails_closed_when_price_expired():
    packed = ServiceAdapterRegistry.from_payload({
        "schema_version": 1,
        "records": [{
            "id": "expired-vid", "service": "video", "provider": "deepinfra",
            "model_id": "test/vid", "adapter_id": "deepinfra_inference_video_v1",
            "adapter_abi": 1, "request_shape": "deepinfra_native_json",
            "response_shape": "video_url", "price_unit": "per_second",
            "price_estimate_usd": 0.05, "price_expires_on": "2026-01-01",
        }],
    })
    selected = packed.resolve("video", "deepinfra", "test/vid")
    with pytest.raises(ServiceContractError, match="stale|expired"):
        estimate_media_cost(selected, {"duration": 5}, today=date(2026, 12, 2))


def test_malformed_price_expiry_fails_closed():
    packed = ServiceAdapterRegistry.from_payload({
        "schema_version": 1,
        "records": [{
            "id": "bad-expiry", "service": "tts", "provider": "deepinfra", "model_id": "x",
            "adapter_id": "deepinfra_inference_tts_v1", "adapter_abi": 1,
            "request_shape": "json", "response_shape": "audio", "input_field": "text",
            "price_per_million": 1, "price_expires_on": "not-a-date",
        }],
    })
    assert packed.records and not packed.records[0].price_is_current(date(2026, 10, 23))


def test_embedding_prefixes_keep_document_and_query_spaces_and_force_namespace_change():
    document, selected = embedding_input("deepinfra", "google/embeddinggemma-300m",
                                         "a corpus passage", kind="document")
    query, _ = embedding_input("deepinfra", "google/embeddinggemma-300m",
                               "find evidence", kind="query")
    namespace, same = embedding_namespace("api:deepinfra:google/embeddinggemma-300m",
                                          "deepinfra", "google/embeddinggemma-300m")
    assert selected.expectation and same.expectation
    assert document == "title: none | text: a corpus passage"
    assert query == "task: search result | query: find evidence"
    assert namespace.startswith("api:deepinfra:google/embeddinggemma-300m#repr-")


def test_ocr_request_uses_only_the_known_vision_content_shape_without_prompt_in_pack():
    body, selected = ocr_request("deepinfra", "Qwen/Qwen3.5-397B-A17B",
                                 "transcribe safely", "data:image/png;base64,AAAA")
    assert selected.expectation and selected.expectation.source_url.endswith("/api")
    content = body["messages"][0]["content"]
    assert content == [
        {"type": "text", "text": "transcribe safely"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]


def test_service_pack_rejects_executable_or_unknown_fields():
    with pytest.raises(ServiceContractError, match="unsupported service expectation field"):
        ServiceAdapterRegistry.from_payload({
            "schema_version": 1,
            "records": [{
                "id": "unsafe", "service": "tts", "provider": "deepinfra", "model_id": "x",
                "adapter_id": "deepinfra_inference_tts_v1", "adapter_abi": 1,
                "request_shape": "json", "response_shape": "audio", "prompt": "do unsafe work",
            }],
        })


def test_synchronous_contracts_disallow_webhook_and_stream():
    reg = registry()
    for row in reg.records:
        assert "webhook" not in row.allowed_params, f"{row.model_id} unexpectedly allows webhook"
        assert "stream" not in row.allowed_params, f"{row.model_id} unexpectedly allows stream"
    with pytest.raises(ServiceContractError, match="disallowed parameter"):
        video_request("deepinfra", "ByteDance/Seedance-2.5", "Test", params={"webhook": "https://evil.example"})
    with pytest.raises(ServiceContractError, match="disallowed parameter"):
        tts_request("deepinfra", "hexgrad/Kokoro-82M", "Hi", extra={"stream": True})


def test_cost_estimation_rejects_nan_bool_fractional_and_uses_conservative_defaults():
    today = date(2026, 12, 2)
    veo_req, veo_sel = video_request("deepinfra", "google/veo-3.1-fast", "Nebula")
    assert estimate_media_cost(veo_sel, veo_req.fields, today=today) == pytest.approx(1.20)  # 8s * $0.15/s

    pvid_req, pvid_sel = video_request("deepinfra", "PrunaAI/p-video", "Orbit", params={"duration": 5, "draft": "false"})
    assert estimate_media_cost(pvid_sel, pvid_req.fields, today=today) == pytest.approx(0.10)  # not draft!

    pix_default, pix_sel = video_request("deepinfra", "Pixverse/Pixverse-6-T2V", "City", params={"duration": 5})
    assert estimate_media_cost(pix_sel, pix_default.fields, today=today) == pytest.approx(0.30)  # conservative audio rate
    pix_silent, _ = video_request("deepinfra", "Pixverse/Pixverse-6-T2V", "City",
                                  params={"duration": 5, "generate_audio_switch": False})
    assert estimate_media_cost(pix_sel, pix_silent.fields, today=today) == pytest.approx(0.225)

    ltx_default, ltx_sel = video_request("deepinfra", "Lightricks/LTX-2.3-Fast", "Lab", params={"duration": 6})
    assert estimate_media_cost(ltx_sel, ltx_default.fields, today=today) == pytest.approx(0.36)  # conservative 1080p default

    _, reframe_sel = video_processing_request("deepinfra", "Lightricks/LTX-Reframe", "clip.mp4",
                                              params={"resolution": "3840x2160"})
    assert estimate_media_cost(reframe_sel, {"resolution": "3840x2160", "duration": 5}, today=today) == pytest.approx(2.0)

    for bad_dur in (float("nan"), float("inf"), True, "5s", 0.2):
        with pytest.raises(ServiceContractError):
            estimate_media_cost(ltx_sel, {"duration": bad_dur}, today=today)
    with pytest.raises(ServiceContractError):
        estimate_media_cost(ltx_sel, {"duration": 6, "sample_count": True}, today=today)

    tok_pack = ServiceAdapterRegistry.from_payload({
        "schema_version": 1,
        "records": [{
            "id": "tok-vid", "service": "video", "provider": "deepinfra",
            "model_id": "test/tok", "adapter_id": "deepinfra_inference_video_v1",
            "adapter_abi": 1, "request_shape": "deepinfra_native_json",
            "response_shape": "video_url", "price_unit": "per_million_output_tokens",
            "price_estimate_usd": 1.0, "price_expires_on": "2027-03-01",
        }],
    })
    with pytest.raises(ServiceContractError, match="unsupported price_unit"):
        estimate_media_cost(tok_pack.resolve("video", "deepinfra", "test/tok"), {}, today=today)


def test_video_processing_rejects_local_path_for_json_models_and_overlapping_files():
    with pytest.raises(ServiceContractError, match="URL|data"):
        video_processing_request("deepinfra", "Bria/video_increase_resolution", "C:/clips/local.mp4")
    with pytest.raises(ServiceContractError, match="both params and files"):
        video_request("deepinfra", "Lightricks/LTX-2.3-Fast", "Go",
                      params={"image_url": "https://cdn.example/a.png"},
                      files={"image_url": "local.png"})


def test_parse_media_response_ignores_negative_or_nan_cost_and_infers_video_ext():
    _, sel = video_request("deepinfra", "FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers", "Hi")
    res_neg = parse_media_response(sel, {
        "video_url": "https://cdn.example/out.webm?sig=1",
        "inference_status": {"cost": -5.0},
    })
    assert res_neg.cost_usd is None and res_neg.output_format == "webm"
    res_nan = parse_media_response(sel, {
        "video_url": "https://cdn.example/out.mp4",
        "inference_status": {"cost": float("nan")},
    })
    assert res_nan.cost_usd is None
