"""load_config rejects shapes the validators can't meaningfully check."""
from __future__ import annotations

import pytest

from sentrysdr.config import ConfigError, load_config


def write_config(tmp_path, body: str) -> str:
    path = tmp_path / "config.toml"
    path.write_text(body)
    return path


def test_accepts_well_formed_lists(tmp_path):
    cfg = load_config(write_config(tmp_path, """
        [sdr]
        serials = ["SER1", "SER2"]
        [server]
        extra_origins = ["https://a.example.com"]
        [proxy]
        trusted_proxies = ["127.0.0.1"]
        [binaries]
        search_dirs = ["/opt/bin"]
    """))
    assert cfg.serials == ["SER1", "SER2"]
    assert cfg.extra_origins == ["https://a.example.com"]
    assert cfg.trusted_proxies == ["127.0.0.1"]
    assert [str(p) for p in cfg.bin_dirs] == ["/opt/bin"]


@pytest.mark.parametrize("body,key", [
    ('[sdr]\nserials = "12345678"', "sdr.serials"),
    ('[sdr]\nserials = [1, 2]', "sdr.serials"),
    ('[server]\nextra_origins = "https://a.example.com"', "server.extra_origins"),
    ('[proxy]\ntrusted_proxies = "127.0.0.1"', "proxy.trusted_proxies"),
    ('[binaries]\nsearch_dirs = "/opt/bin"', "binaries.search_dirs"),
])
def test_scalar_or_mixed_list_is_rejected(tmp_path, body, key):
    with pytest.raises(ConfigError, match=key):
        load_config(write_config(tmp_path, body))


def test_bad_number_raises_config_error_naming_key(tmp_path):
    with pytest.raises(ConfigError, match=r"server\.bind_port"):
        load_config(write_config(tmp_path, '[server]\nbind_port = "eight"'))
    with pytest.raises(ConfigError, match=r"calls\.hang_seconds"):
        load_config(write_config(tmp_path, "[calls]\nhang_seconds = 'a lot'"))
    with pytest.raises(ConfigError, match=r"master\.spool_max_mb"):
        load_config(write_config(tmp_path, "[master]\nspool_max_mb = 'big'"))
