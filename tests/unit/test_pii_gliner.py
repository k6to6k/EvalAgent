from openkb_eval.judge.pii_gliner import GlinerPiiDetector


class _FakeGliner:
    def __init__(self, items):
        self.items = items
        self.calls = []

    def predict_entities(self, text, labels, threshold):
        self.calls.append((text, labels, threshold))
        return self.items


def test_gliner_detector_normalizes_spans_and_labels() -> None:
    model = _FakeGliner([
        {"start": 0, "end": 2, "label": "person", "score": 0.9},
        {"start": 2, "end": 13, "label": "phone number", "score": 0.8},
        {"start": 13, "end": 15, "label": "person", "score": 0.7},
        {"start": 15, "end": 20, "label": "address", "score": 0.6},
    ])
    detector = GlinerPiiDetector(model=model, threshold=0.55, provenance="test-model")
    findings = detector.analyze("张三13800001234李四北京市海淀区")
    assert [f.entity_type for f in findings] == ["PERSON", "PHONE_NUMBER", "PERSON", "ADDRESS"]
    assert all(f.unmasked for f in findings)
    assert model.calls == [("张三13800001234李四北京市海淀区",
                            ["person", "phone number", "email address", "id number", "address"],
                            0.55)]
    assert "test-model" in detector.version
    assert detector.evaluator_llm is False


def test_gliner_detector_marks_masked_text_and_rejects_invalid_spans() -> None:
    detector = GlinerPiiDetector(model=_FakeGliner([
        {"start": 0, "end": 2, "label": "person", "score": 0.9},
    ]), provenance="test-model")
    findings = detector.analyze("张*")
    assert findings[0].entity_type == "PERSON"
    assert findings[0].unmasked is False

    bad = GlinerPiiDetector(model=_FakeGliner([
        {"start": 0, "end": 99, "label": "person", "score": 0.9},
    ]), provenance="test-model")
    try:
        bad.analyze("张三")
    except RuntimeError as exc:
        assert "无效位置" in str(exc)
    else:
        raise AssertionError("invalid GLiNER span must fail closed")
