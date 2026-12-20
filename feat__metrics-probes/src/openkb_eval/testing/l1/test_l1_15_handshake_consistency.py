"""L1-15，见适配器协议规范 §6.1。"""

from dataclasses import replace

from openkb_eval.probes.capability import parse_capability, parse_capability_envelope
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_15_handshake_consistency(l1_adapter: L1Adapter) -> None:
    sdk = parse_capability(l1_adapter.sdk_capability())
    http = parse_capability_envelope(l1_adapter.http_capability())
    sdk_version = tuple((sdk.probe_version.split(".") + ["0"])[:3])
    http_version = tuple((http.probe_version.split(".") + ["0"])[:3])
    assert sdk_version == http_version
    assert sdk == replace(http, probe_version=sdk.probe_version)
