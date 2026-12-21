"""Offline unit tests for LoRA training-status error enrichment.

These call ``enrich_lora_training_status`` directly on plain dicts: no TestClient,
no fake ACE-Step server, and no GPU/network access are required.
"""

import pytest

from openmusic import main

OOM_STATUS = "CUDA out of memory while allocating"
OOM_UPSTREAM_ERROR = "RuntimeError: allocation failed on device 0"
QUANT_STATUS = "Failed: model must be non-quantized for training"


@pytest.mark.parametrize("error_value", ["", None])
def test_lora_empty_error_oom_status_gets_guidance(error_value):
    data = {
        "is_training": False,
        "current_step": 3,
        "status": OOM_STATUS,
        "error": error_value,
    }
    result = main.enrich_lora_training_status(data)
    assert result["error"] == main.LORA_OOM_STATUS_ERROR
    assert result["status"] == OOM_STATUS
    assert result["current_step"] == 3
    assert data["error"] == error_value  # input dict is not mutated


def test_lora_missing_error_key_oom_status_gets_guidance():
    data = {"status": OOM_STATUS, "current_step": 3}
    result = main.enrich_lora_training_status(data)
    assert result["error"] == main.LORA_OOM_STATUS_ERROR
    assert result["status"] == OOM_STATUS


@pytest.mark.parametrize(
    "status,error,guidance",
    [
        (OOM_STATUS, OOM_UPSTREAM_ERROR, main.LORA_OOM_STATUS_ERROR),
        (
            "Epoch 1/2",
            "CUDA out of memory: tried to allocate 2.00 GiB",
            main.LORA_OOM_STATUS_ERROR,
        ),
        (QUANT_STATUS, OOM_UPSTREAM_ERROR, main.LORA_QUANTIZATION_STATUS_ERROR),
        (
            "Training step 5",
            "requires non-quantized weights",
            main.LORA_QUANTIZATION_STATUS_ERROR,
        ),
    ],
)
def test_lora_nonempty_upstream_error_is_preserved_and_augmented(status, error, guidance):
    data = {"status": status, "error": error}
    result = main.enrich_lora_training_status(data)
    enriched_error = result["error"]
    assert enriched_error.startswith(error)  # upstream text kept verbatim
    assert guidance in enriched_error
    assert enriched_error != error  # guidance was appended, not substituted
    assert result["status"] == status
    assert data["error"] == error  # input dict is not mutated


def test_lora_enrichment_is_idempotent():
    once = main.enrich_lora_training_status(
        {"status": OOM_STATUS, "error": OOM_UPSTREAM_ERROR}
    )
    twice = main.enrich_lora_training_status(once)
    assert twice["error"] == once["error"]


@pytest.mark.parametrize("error", [None, "", "Corrupt audio file"])
def test_lora_normal_progress_status_is_unchanged(error):
    data = {
        "is_training": True,
        "current_step": 12,
        "current_loss": 0.25,
        "status": "Epoch 1/2",
        "error": error,
    }
    result = main.enrich_lora_training_status(data)
    assert result == data
    assert result["error"] == error
    assert main.LORA_OOM_STATUS_ERROR not in str(result)
    assert main.LORA_QUANTIZATION_STATUS_ERROR not in str(result)
