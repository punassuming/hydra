"""The worker caps how much of each output stream a run_end event carries."""

import worker.worker as worker_module


def test_clip_output_leaves_short_output_alone():
    assert worker_module.clip_output("ok\n", 64) == ("ok\n", False)


def test_clip_output_keeps_head_and_tail():
    text = "a" * 100 + "b" * 100
    clipped, truncated = worker_module.clip_output(text, 20)
    assert truncated
    assert clipped.startswith("a" * 10 + "\n")
    assert clipped.endswith("\n" + "b" * 10)
    assert "180 bytes omitted" in clipped


def test_clip_output_does_not_split_characters():
    clipped, truncated = worker_module.clip_output("é" * 50, 11)
    assert truncated
    clipped.encode("utf-8")  # valid text, no lone surrogates
    assert "�" not in clipped


def test_max_log_bytes_reads_the_environment(monkeypatch):
    monkeypatch.delenv("HYDRA_MAX_LOG_BYTES", raising=False)
    assert worker_module.get_max_log_bytes() == worker_module.DEFAULT_MAX_LOG_BYTES
    monkeypatch.setenv("HYDRA_MAX_LOG_BYTES", "2048")
    assert worker_module.get_max_log_bytes() == 2048
    monkeypatch.setenv("HYDRA_MAX_LOG_BYTES", "-5")
    assert worker_module.get_max_log_bytes() == worker_module.DEFAULT_MAX_LOG_BYTES
