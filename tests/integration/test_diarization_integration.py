"""Diarization integration on the committed two-voice fixture (real engine).

Runs only when the [diarization] extra is installed. Models are downloaded
once into a stable per-machine cache (`~/.cache/talkthrough-test-models`,
overridable via TALKTHROUGH_TEST_MODEL_CACHE — CI persists it with
actions/cache) and handed to the pipeline through the offline-preseed env
paths, so the per-test TALKTHROUGH_HOME stays a throwaway tmp dir.

CI determinism: every engine run here passes an explicit ``num_speakers`` —
threshold-mode clustering on synthetic TTS voices is the documented flaky
path. Threshold-mode behavior is exercised by the manual hostile pass.

Ordering note: tests that MUTATE the job store come last.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

import pytest
from tests.integration.fixture_facts import (
    INTERRUPT_KEYWORDS,
    INTERRUPT_M4A,
    INTERRUPT_NUM_SPEAKERS,
    INTERRUPT_TURNS_MS,
    MEETING_M4A,
    TWO_VOICE_KEYWORDS,
    TWO_VOICE_M4A,
    TWO_VOICE_NUM_SPEAKERS,
    TWO_VOICE_TURNS_MS,
)

from talkthrough_mcp.core import diarize, jobs, pipeline
from talkthrough_mcp.core.errors import ToolFailureError, ValidationError
from talkthrough_mcp.core.pipeline import ProcessResult

pytestmark = [
    pytest.mark.timeout(900),
    pytest.mark.skipif(
        not diarize.engine_available(), reason="sherpa-onnx [diarization] extra not installed"
    ),
]

_ENV_KEYS = (
    "TALKTHROUGH_HOME",
    "TALKTHROUGH_WHISPER_MODEL",
    "TALKTHROUGH_DIARIZE",
    "TALKTHROUGH_DIARIZATION_SEG_MODEL",
    "TALKTHROUGH_DIARIZATION_EMB_MODEL",
    "TALKTHROUGH_DIARIZATION_THRESHOLD",
)


def _models_cache() -> Path:
    override = os.environ.get("TALKTHROUGH_TEST_MODEL_CACHE")
    return Path(override) if override else Path.home() / ".cache" / "talkthrough-test-models"


@pytest.fixture(scope="session")
def diarization_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    saved = {key: os.environ.get(key) for key in _ENV_KEYS}

    # Download-once into the stable cache (exercises ensure_model_file for
    # real on a cold machine), then preseed the tmp-home run via env paths.
    os.environ["TALKTHROUGH_HOME"] = str(_models_cache())
    seg_path = diarize.ensure_model_file(
        diarize.SEGMENTATION_MODELS[diarize.DEFAULT_SEGMENTATION_MODEL]
    )
    emb_path = diarize.ensure_model_file(
        diarize.EMBEDDING_MODELS[diarize.DEFAULT_EMBEDDING_MODEL]
    )

    home = tmp_path_factory.mktemp("talkthrough-diarize-home")
    os.environ["TALKTHROUGH_HOME"] = str(home)
    os.environ["TALKTHROUGH_WHISPER_MODEL"] = "tiny"
    os.environ["TALKTHROUGH_DIARIZATION_SEG_MODEL"] = str(seg_path)
    os.environ["TALKTHROUGH_DIARIZATION_EMB_MODEL"] = str(emb_path)
    os.environ.pop("TALKTHROUGH_DIARIZE", None)
    os.environ.pop("TALKTHROUGH_DIARIZATION_THRESHOLD", None)
    yield home
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(scope="session")
def two_voice(diarization_home: Path) -> ProcessResult:
    return pipeline.process_media(
        str(TWO_VOICE_M4A),
        diarize_speakers=True,
        num_speakers=TWO_VOICE_NUM_SPEAKERS,
    )


@pytest.fixture(scope="session")
def interrupted(diarization_home: Path) -> ProcessResult:
    return pipeline.process_media(
        str(INTERRUPT_M4A),
        diarize_speakers=True,
        num_speakers=INTERRUPT_NUM_SPEAKERS,
    )


def _expected_label(t0_ms: int, t1_ms: int) -> str | None:
    midpoint = (t0_ms + t1_ms) / 2
    for start, end, label in TWO_VOICE_TURNS_MS:
        if start <= midpoint <= end:
            return label
    return None


def _interrupt_expected_label(t0_ms: int, t1_ms: int) -> str | None:
    midpoint = (t0_ms + t1_ms) / 2
    for start, end, label in INTERRUPT_TURNS_MS:
        if start <= midpoint <= end:
            return label
    return None


# --- fresh run ----------------------------------------------------------------


def test_exactly_two_speakers_detected(two_voice: ProcessResult) -> None:
    diarization = two_voice.manifest.transcript.diarization
    assert diarization is not None and diarization.available
    assert diarization.detected_num_speakers == TWO_VOICE_NUM_SPEAKERS
    assert diarization.requested_num_speakers == TWO_VOICE_NUM_SPEAKERS
    assert [stat.label for stat in diarization.speakers] == ["S1", "S2"]
    assert diarization.engine == "sherpa-onnx"
    assert diarization.turns, "turns must be persisted for range queries and amends"
    assert two_voice.manifest.transcript.words, "new diarized jobs persist word timings"


def test_segments_attributed_per_fixture_facts(two_voice: ProcessResult) -> None:
    segments = two_voice.manifest.transcript.segments
    assert segments, "whisper tiny must produce segments"
    scored = [
        (segment.speaker, _expected_label(segment.t0_ms, segment.t1_ms))
        for segment in segments
    ]
    comparable = [(got, want) for got, want in scored if want is not None]
    matches = sum(1 for got, want in comparable if got == want)
    assert matches / len(comparable) >= 0.8, f"attribution disagrees with facts: {scored}"


def test_two_voice_keywords_survive_whisper(two_voice: ProcessResult) -> None:
    text = two_voice.manifest.transcript.full_text().lower()
    assert any(keyword in text for keyword in TWO_VOICE_KEYWORDS), text


def test_interrupt_fixture_splits_at_words_without_text_loss(
    interrupted: ProcessResult,
) -> None:
    transcript = interrupted.manifest.transcript
    diarization = transcript.diarization
    assert diarization is not None and diarization.available
    assert diarization.detected_num_speakers == INTERRUPT_NUM_SPEAKERS
    assert transcript.words
    assert any(keyword in transcript.full_text().lower() for keyword in INTERRUPT_KEYWORDS)

    expected = " ".join("".join(word.text for word in transcript.words).split())
    served = " ".join(" ".join(segment.text for segment in transcript.segments).split())
    assert served == expected, "word attribution must neither lose nor duplicate text"

    labelled = [segment for segment in transcript.segments if segment.speaker]
    assert {segment.speaker for segment in labelled} == {"S1", "S2"}
    transitions = [
        (left, right)
        for left, right in pairwise(labelled)
        if left.speaker != right.speaker
    ]
    assert len(transitions) >= 2, [(item.text, item.speaker) for item in labelled]
    word_starts = {word.t0_ms for word in transcript.words}
    word_ends = {word.t1_ms for word in transcript.words}
    assert all(
        left.t1_ms in word_ends and right.t0_ms in word_starts
        for left, right in transitions
    )

    comparable = [
        (segment.speaker, _interrupt_expected_label(segment.t0_ms, segment.t1_ms))
        for segment in labelled
        if _interrupt_expected_label(segment.t0_ms, segment.t1_ms) is not None
    ]
    assert sum(got == want for got, want in comparable) / len(comparable) >= 0.8, comparable


def test_roster_aggregates_are_consistent(two_voice: ProcessResult) -> None:
    diarization = two_voice.manifest.transcript.diarization
    assert diarization is not None
    for stat in diarization.speakers:
        turns = [turn for turn in diarization.turns if turn.speaker == stat.label]
        assert stat.turn_count == len(turns)
        assert stat.talk_time_ms == sum(turn.t1_ms - turn.t0_ms for turn in turns)
        assert stat.first_ms == min(turn.t0_ms for turn in turns)
        assert stat.last_ms == max(turn.t1_ms for turn in turns)


def test_diarization_survives_disk_round_trip(two_voice: ProcessResult) -> None:
    loaded = jobs.load_job(two_voice.manifest.job_id)
    assert loaded == two_voice.manifest


def test_summary_carries_compact_diarization_block(two_voice: ProcessResult) -> None:
    summary = pipeline.summarize(two_voice)
    block = summary["diarization"]
    assert block["available"] is True
    assert block["detected_num_speakers"] == TWO_VOICE_NUM_SPEAKERS
    assert block["requested_num_speakers"] == TWO_VOICE_NUM_SPEAKERS
    assert block["attribution_precision"] == "word"
    assert {
        "label",
        "talk_time_ms",
        "turn_count",
        "longest_turn_at_ms",
        "longest_turn_duration_ms",
        "longest_turn_ms",
    } == set(block["speakers"][0])
    preview = summary["transcript"]["preview_segments"]
    assert any(entry.get("speaker") for entry in preview)


def test_idempotent_rerun_reuses_without_amend(two_voice: ProcessResult) -> None:
    rerun = pipeline.process_media(
        str(TWO_VOICE_M4A), diarize_speakers=True, num_speakers=TWO_VOICE_NUM_SPEAKERS
    )
    assert rerun.reused is True
    assert rerun.amended is False
    assert rerun.elapsed_s < 5
    assert rerun.manifest == two_voice.manifest


def test_non_diarize_call_keeps_the_superset(two_voice: ProcessResult) -> None:
    rerun = pipeline.process_media(str(TWO_VOICE_M4A))
    assert rerun.reused is True
    assert rerun.amended is False
    diarization = rerun.manifest.transcript.diarization
    assert diarization is not None and diarization.available


# --- server tool surface on the diarized job -----------------------------------


def test_get_transcript_serves_speakers_roster_and_prefixes(two_voice: ProcessResult) -> None:
    from talkthrough_mcp.server import get_transcript

    job_id = two_voice.manifest.job_id
    payload = get_transcript(job_id)
    assert payload["diarized"] is True
    assert payload["attribution_precision"] == "word"
    assert "attribution_note" not in payload
    assert [entry["label"] for entry in payload["speakers"]] == ["S1", "S2"]
    assert {
        "label",
        "talk_time_ms",
        "turn_count",
        "longest_turn_at_ms",
        "longest_turn_duration_ms",
        "longest_turn_ms",
    } == set(payload["speakers"][0])
    # the anchor points INSIDE one of that speaker's stored turns
    diarization = two_voice.manifest.transcript.diarization
    assert diarization is not None
    for entry in payload["speakers"]:
        own_turns = [t for t in diarization.turns if t.speaker == entry["label"]]
        assert any(t.t0_ms == entry["longest_turn_at_ms"] for t in own_turns)
        longest = max(own_turns, key=lambda t: (t.t1_ms - t.t0_ms, -t.t0_ms))
        assert entry["longest_turn_at_ms"] == longest.t0_ms
        assert entry["longest_turn_duration_ms"] == longest.t1_ms - longest.t0_ms
        assert entry["longest_turn_ms"] == longest.t0_ms
    speakers_seen = {entry.get("speaker") for entry in payload["segments"]}
    assert {"S1", "S2"} <= speakers_seen

    text = get_transcript(job_id, format="text")["text"]
    assert "S1: " in text and "S2: " in text

    srt = get_transcript(job_id, format="srt")["srt"]
    assert "\nS1: " in srt and "\nS2: " in srt


def test_get_moment_reports_speakers_in_range(two_voice: ProcessResult) -> None:
    import json

    from talkthrough_mcp.server import get_moment

    start, end, label = TWO_VOICE_TURNS_MS[1]
    content = get_moment(two_voice.manifest.job_id, start + 500, end - 500)
    meta = json.loads(content[0])
    assert meta["speakers_in_range"] == [label]
    assert all(
        entry.get("speaker") in {"S1", "S2", None} for entry in meta["transcript"]
    )
    assert any(entry.get("speaker") == label for entry in meta["transcript"])


def test_search_hits_carry_speaker_labels(two_voice: ProcessResult) -> None:
    from talkthrough_mcp.server import search

    payload = search(two_voice.manifest.job_id, "the")
    transcript_hits = [hit for hit in payload["hits"] if hit["source"] == "transcript"]
    assert transcript_hits, "common word must hit the transcript"
    assert any(hit.get("speaker") in {"S1", "S2"} for hit in transcript_hits)


def test_list_jobs_shows_speaker_count_only_when_present(two_voice: ProcessResult) -> None:
    from talkthrough_mcp.server import list_jobs

    payload = list_jobs()
    entry = next(
        item for item in payload["jobs"] if item["job_id"] == two_voice.manifest.job_id
    )
    assert entry["speakers"] == TWO_VOICE_NUM_SPEAKERS


# --- amend path (mutates its own job — meeting fixture, single voice) ----------


def test_amend_adds_diarization_without_rerunning_whisper(
    diarization_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = pipeline.process_media(str(MEETING_M4A))
    assert plain.manifest.transcript.diarization is None
    baseline_texts = [segment.text for segment in plain.manifest.transcript.segments]

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("whisper must not re-run during a diarization amend")

    monkeypatch.setattr(pipeline.stt, "transcribe", boom)
    amended = pipeline.process_media(str(MEETING_M4A), diarize_speakers=True, num_speakers=1)
    assert amended.reused is True
    assert amended.amended is True
    assert amended.manifest.created_at == plain.manifest.created_at
    assert [s.text for s in amended.manifest.transcript.segments] == baseline_texts

    diarization = amended.manifest.transcript.diarization
    assert diarization is not None and diarization.available
    assert diarization.detected_num_speakers == 1
    assert diarization.requested_num_speakers == 1
    assert all(segment.speaker == "S1" for segment in amended.manifest.transcript.segments)

    # persisted, not just in-memory
    assert jobs.load_job(amended.manifest.job_id) == amended.manifest


def test_amend_again_on_explicit_num_speakers_mismatch(
    diarization_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("whisper must not re-run during a diarization amend")

    monkeypatch.setattr(pipeline.stt, "transcribe", boom)
    reclustered = pipeline.process_media(str(MEETING_M4A), diarize_speakers=True, num_speakers=2)
    assert reclustered.amended is True
    diarization = reclustered.manifest.transcript.diarization
    assert diarization is not None and diarization.requested_num_speakers == 2

    settled = pipeline.process_media(str(MEETING_M4A), diarize_speakers=True, num_speakers=2)
    assert settled.reused is True
    assert settled.amended is False


def test_label_changing_amend_persists_names_for_review_across_reload(
    diarization_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External v0.3.0 repro: k=2 → verified names → k=3 → fresh session."""
    import json

    from talkthrough_mcp.server import get_moment, get_transcript, label_speakers

    monkeypatch.setenv("TALKTHROUGH_HOME", str(tmp_path / "pending-review-home"))
    first = pipeline.process_media(
        str(INTERRUPT_M4A),
        diarize_speakers=True,
        num_speakers=2,
    )
    label_speakers(
        first.manifest.job_id,
        {"S1": "Samantha", "S2": "Daniel"},
        {"S1": "fixture first voice", "S2": "fixture second voice"},
    )

    amended = pipeline.process_media(
        str(INTERRUPT_M4A),
        diarize_speakers=True,
        num_speakers=3,
    )
    current = amended.manifest.transcript.diarization
    assert current is not None and current.labels_changed is True
    assert current.speaker_names is None
    assert current.speaker_name_evidence is None
    assert current.speaker_names_pending_review == {
        "S1": "Samantha",
        "S2": "Daniel",
    }
    assert current.speaker_name_evidence_pending_review == {
        "S1": "fixture first voice",
        "S2": "fixture second voice",
    }
    assert current.speaker_names_pending_review_context is not None
    assert set(current.speaker_names_pending_review_context) == {"S1", "S2"}
    assert all(
        context.longest_turn_at_ms is not None
        for context in current.speaker_names_pending_review_context.values()
    )

    reloaded = jobs.load_job(first.manifest.job_id).transcript.diarization
    assert reloaded is not None
    assert reloaded.speaker_names_pending_review == current.speaker_names_pending_review
    transcript = get_transcript(first.manifest.job_id)
    summary = pipeline.summarize(amended)["diarization"]
    assert transcript["speaker_names_pending_review_note"] == summary[
        "speaker_names_pending_review_note"
    ]

    # F1/F3 exact lifecycle: label a voice that exists only in the k=3
    # generation, then shrink back to k=2. All three identities survive and
    # S3 remains publicly removable even though it is no longer in the roster.
    assert any(stat.label == "S3" for stat in current.speakers)
    label_speakers(
        first.manifest.job_id,
        {"S3": "Ghost"},
        {"S3": "third cluster in the k=3 generation"},
    )
    pipeline.process_media(
        str(INTERRUPT_M4A),
        diarize_speakers=True,
        num_speakers=2,
    )
    shrunk = jobs.load_job(first.manifest.job_id).transcript.diarization
    assert shrunk is not None
    assert shrunk.speaker_names_pending_review == {
        "S1": "Samantha",
        "S2": "Daniel",
        "S3": "Ghost",
    }
    assert shrunk.speaker_names_pending_review_context is not None
    old_s3_anchor = shrunk.speaker_names_pending_review_context[
        "S3"
    ].longest_turn_at_ms
    assert old_s3_anchor is not None
    moment = json.loads(
        get_moment(
            first.manifest.job_id,
            old_s3_anchor,
            old_s3_anchor + 500,
        )[0]
    )
    assert moment["range"]["start_ms"] == old_s3_anchor
    assert "audio-only" in moment["note"]

    stale_removed = label_speakers(first.manifest.job_id, {"S3": None})
    assert "S3" not in stale_removed["speaker_names_pending_review"]
    assert "speaker_names_pending_review_stale_labels" not in stale_removed

    # Re-verifying one current label activates only that identity and leaves
    # the other one pending for a later decision.
    reviewed = label_speakers(
        first.manifest.job_id,
        {"S1": "Samantha"},
        {"S1": "re-verified on current k=2 roster"},
    )
    assert reviewed["mapping_count"] == 1
    final = jobs.load_job(first.manifest.job_id).transcript.diarization
    assert final is not None
    assert final.speaker_names == {"S1": "Samantha"}
    assert final.speaker_names_pending_review == {"S2": "Daniel"}
    final_cleanup = label_speakers(first.manifest.job_id, {"S2": None})
    assert "speaker_names_pending_review" not in final_cleanup
    assert final_cleanup["mapping_count"] == 1


def test_full_force_preserves_active_and_pending_names_transactionally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from talkthrough_mcp.core.diarize import Diarization
    from talkthrough_mcp.server import label_speakers

    monkeypatch.setenv("TALKTHROUGH_HOME", str(tmp_path / "force-home"))
    first = pipeline.process_media(
        str(INTERRUPT_M4A), diarize_speakers=True, num_speakers=2
    )
    label_speakers(
        first.manifest.job_id,
        {"S1": "Samantha"},
        {"S1": "verified on the original two-speaker roster"},
    )
    pipeline.process_media(
        str(INTERRUPT_M4A), diarize_speakers=True, num_speakers=3
    )
    label_speakers(
        first.manifest.job_id,
        {"S2": "Daniel"},
        {"S2": "verified on the current three-speaker roster"},
    )
    directory = jobs.job_dir(first.manifest.job_id)

    def snapshot() -> dict[str, bytes]:
        return {
            path.relative_to(directory).as_posix(): path.read_bytes()
            for path in directory.rglob("*")
            if path.is_file()
            and path.name != jobs.LOCK_NAME
            and jobs.REPROCESS_PREFIX not in path.parts
        }

    before_failure = snapshot()

    def failed_diarization(
        _wav: Path,
        transcript: object,
        _request: object,
        _report: object,
        _diarizer: object = None,
    ) -> None:
        transcript.diarization = Diarization(  # type: ignore[attr-defined]
            available=False, reason="controlled engine failure"
        )

    with monkeypatch.context() as failure:
        failure.setattr(pipeline, "_run_diarization", failed_diarization)
        with pytest.raises(ToolFailureError, match="could not rebuild speaker labels"):
            pipeline.process_media(
                str(INTERRUPT_M4A),
                force=True,
                diarize_speakers=True,
                num_speakers=2,
            )
    assert snapshot() == before_failure
    assert not list(directory.glob(f"{jobs.REPROCESS_PREFIX}*"))

    rebuilt = pipeline.process_media(
        str(INTERRUPT_M4A),
        force=True,
        diarize_speakers=True,
        num_speakers=2,
    )
    current = rebuilt.manifest.transcript.diarization
    assert current is not None and current.available
    assert current.speaker_names is None
    assert current.speaker_names_pending_review == {
        "S1": "Samantha",
        "S2": "Daniel",
    }
    assert current.speaker_names_pending_review_context is not None
    assert set(current.speaker_names_pending_review_context) == {"S1", "S2"}
    assert rebuilt.manifest.transcript.words
    assert any(segment.speaker for segment in rebuilt.manifest.transcript.segments)
    summary = pipeline.summarize(rebuilt)["diarization"]
    assert "force_identity_review_note" in summary
    assert jobs.load_job(first.manifest.job_id).transcript.diarization == current
    assert not list(directory.glob(f"{jobs.REPROCESS_PREFIX}*"))


@pytest.fixture
def amend_job(
    two_voice: ProcessResult, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> ProcessResult:
    """Start each model change from the same unmodified two-voice job."""
    job_id = two_voice.manifest.job_id
    source = jobs.job_dir(job_id)
    monkeypatch.setenv("TALKTHROUGH_HOME", str(tmp_path))
    shutil.copytree(source, jobs.job_dir(job_id))
    return two_voice


def _embedding_path(name: str) -> str:
    with pytest.MonkeyPatch.context() as env:
        env.setenv("TALKTHROUGH_HOME", str(_models_cache()))
        return str(diarize.ensure_model_file(diarize.EMBEDDING_MODELS[name]))


@pytest.mark.parametrize(
    "model_name",
    ["wespeaker_en_voxceleb_resnet34_LM", "3dspeaker_speech_campplus_sv_en_voxceleb_16k"],
)
def test_explicit_diarize_amends_on_embedding_model_change(
    amend_job: ProcessResult, monkeypatch: pytest.MonkeyPatch, model_name: str
) -> None:
    """A different embedding model re-runs only diarization on explicit request."""
    stored = amend_job.manifest.transcript.diarization
    assert stored is not None and stored.available

    embedding_path = _embedding_path(model_name)
    monkeypatch.setenv("TALKTHROUGH_DIARIZATION_EMB_MODEL", embedding_path)
    assert stored.embedding_model != embedding_path

    # an env change WITHOUT explicit intent must not invalidate the store
    untouched = pipeline.process_media(str(TWO_VOICE_M4A))
    assert untouched.reused is True and untouched.amended is False
    untouched_diarization = untouched.manifest.transcript.diarization
    assert untouched_diarization is not None
    assert untouched_diarization.embedding_model == stored.embedding_model

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("whisper must not re-run during an emb-change amend")

    monkeypatch.setattr(pipeline.stt, "transcribe", boom)
    amended = pipeline.process_media(
        str(TWO_VOICE_M4A), diarize_speakers=True, num_speakers=TWO_VOICE_NUM_SPEAKERS
    )
    assert amended.reused is True and amended.amended is True
    assert amended.manifest.created_at == amend_job.manifest.created_at
    after = amended.manifest.transcript.diarization
    assert after is not None and after.available
    assert after.embedding_model == embedding_path
    assert after.amend_reason == "embedding_model"
    assert after.detected_num_speakers == TWO_VOICE_NUM_SPEAKERS
    assert [stat.label for stat in after.speakers] == ["S1", "S2"]

    # labels re-landed correctly under the new model
    scored = [
        (segment.speaker, _expected_label(segment.t0_ms, segment.t1_ms))
        for segment in amended.manifest.transcript.segments
    ]
    comparable = [(got, want) for got, want in scored if want is not None]
    matches = sum(1 for got, want in comparable if got == want)
    assert matches / len(comparable) >= 0.8, f"re-attribution disagrees: {scored}"

    # a repeat call with the SAME resolved model settles back to plain reuse
    settled = pipeline.process_media(
        str(TWO_VOICE_M4A), diarize_speakers=True, num_speakers=TWO_VOICE_NUM_SPEAKERS
    )
    assert settled.reused is True and settled.amended is False


def test_failed_amend_construction_leaves_stored_labels_untouched(
    amend_job: ProcessResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v0.2.3 fail-fast — the 0.2.2-eval failure injection, end-to-end: a
    fat-fingered TALKTHROUGH_DIARIZATION_EMB_MODEL + explicit diarize=true
    on a job with WORKING labels errors out (store byte-identical) instead
    of overwriting them with available:false; correcting the env amends
    cleanly right after."""
    good_emb = _embedding_path("wespeaker_en_voxceleb_resnet34_LM")
    manifest_path = jobs.job_dir(amend_job.manifest.job_id) / "manifest.json"
    stored = jobs.load_job(amend_job.manifest.job_id).transcript.diarization
    assert stored is not None and stored.available
    before = manifest_path.read_bytes()

    monkeypatch.setenv("TALKTHROUGH_DIARIZATION_EMB_MODEL", "nemo_titanet_smal")

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("whisper must not re-run during a failed amend")

    monkeypatch.setattr(pipeline.stt, "transcribe", boom)
    with pytest.raises(ValidationError, match="nemo_titanet_smal"):
        pipeline.process_media(
            str(TWO_VOICE_M4A), diarize_speakers=True, num_speakers=TWO_VOICE_NUM_SPEAKERS
        )
    assert manifest_path.read_bytes() == before, "store must stay byte-identical"
    survivor = jobs.load_job(amend_job.manifest.job_id).transcript.diarization
    assert survivor is not None and survivor.available
    assert [stat.label for stat in survivor.speakers] == ["S1", "S2"]

    # recovery: fixed env (differs from the default model) → the
    # same call now amends and lands fresh labels
    monkeypatch.setenv("TALKTHROUGH_DIARIZATION_EMB_MODEL", good_emb)
    recovered = pipeline.process_media(
        str(TWO_VOICE_M4A), diarize_speakers=True, num_speakers=TWO_VOICE_NUM_SPEAKERS
    )
    assert recovered.reused is True and recovered.amended is True
    after = recovered.manifest.transcript.diarization
    assert after is not None and after.available
    assert after.embedding_model == good_emb
    assert [stat.label for stat in after.speakers] == ["S1", "S2"]
