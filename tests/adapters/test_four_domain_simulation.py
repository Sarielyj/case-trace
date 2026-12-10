from __future__ import annotations


def test_fake_adapter_runs_same_contract_for_all_four_synthetic_domains(service):
    outcomes = [service.adapter.simulate(sample_id) for sample_id in service.adapter.sample_ids]

    assert {item["domain"] for item in outcomes} == {
        "three_d_object",
        "two_d_primitive",
        "image_layer",
        "timeline_clip",
    }
    assert all(item["status"] == "synthetic_simulation" for item in outcomes)
    assert all(item["before"] and item["after"] and item["verification"] for item in outcomes)
    assert all(item["request"] and item["execution"] for item in outcomes)
    assert all(item["teaching_steps"] and item["recording_status"] for item in outcomes)
    assert all(
        item["flow_order"] == [
            "request", "before", "execution", "after", "verification", "teaching", "recording"
        ]
        for item in outcomes
    )


def test_simulation_does_not_claim_a_verified_real_software_tutorial(service):
    outcome = service.adapter.simulate(service.adapter.sample_ids[0])

    assert outcome["validated_for_real_software"] is False
    assert outcome["tutorial_status"] == "not_verified"
