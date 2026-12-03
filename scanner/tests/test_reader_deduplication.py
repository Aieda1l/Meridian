from scanner.src.nfc_reader import NfcReaderThread
from scanner.src.qr_reader import QrReaderThread
from scanner.src import qr_reader


def test_nfc_held_card_emits_once_until_removal():
    reader = NfcReaderThread()
    uri = "frcattend://checkin?serial=synthetic-card"

    assert reader._should_emit_uri(uri)
    assert not reader._should_emit_uri(uri)
    assert not reader._should_emit_uri(uri)

    reader._reset_card_presence()
    assert not reader._should_emit_uri(uri)
    reader._reset_card_presence()
    reader._reset_card_presence()

    assert reader._should_emit_uri(uri)


def test_nfc_different_attendance_card_can_be_read_without_a_poll_gap():
    reader = NfcReaderThread()

    assert reader._should_emit_uri("frcattend://checkin?serial=first")
    assert reader._should_emit_uri("frcattend://checkin?serial=second")
    assert not reader._should_emit_uri("frcattend://checkin?serial=second")


def test_qr_remains_gated_when_reader_resumes_with_same_code_held(monkeypatch):
    reader = QrReaderThread(selfie_enabled=False)
    uri = "frcattend://checkin?serial=synthetic-card&code=123456"

    assert reader._should_emit_qr(uri)
    reader._paused = True
    reader.resume()

    assert not reader._should_emit_qr(uri)

    clock = [10.0]
    monkeypatch.setattr(qr_reader.time, "monotonic", lambda: clock[0])
    reader._reset_qr_presence()
    assert not reader._should_emit_qr(uri)
    reader._reset_qr_presence()
    clock[0] += 0.6
    reader._reset_qr_presence()

    assert reader._should_emit_qr(uri)


def test_rotating_qr_stays_gated_until_stable_absence(monkeypatch):
    reader = QrReaderThread(selfie_enabled=False)

    assert reader._should_emit_qr("frcattend://checkin?serial=synthetic-card&code=123456")
    assert not reader._should_emit_qr("frcattend://checkin?serial=synthetic-card&code=654321")

    clock = [10.0]
    monkeypatch.setattr(qr_reader.time, "monotonic", lambda: clock[0])
    reader._reset_qr_presence()
    clock[0] += 0.6
    reader._reset_qr_presence()

    assert reader._should_emit_qr("frcattend://checkin?serial=synthetic-card&code=654321")
