"""Regression: the persisted image matrix must select its transport explicitly."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "docker" / "image-verify.sh"


def test_plugin_matrix_selects_legacy_rabbitmq_transport() -> None:
    script = SCRIPT.read_text()
    matrix = script[script.index("for plugin in \"${PLUGIN_TYPES[@]}\""):]
    env_start = matrix.index("env_args=(")
    env_args = matrix[env_start:matrix.index("\n  )", env_start)]
    assert '-e "MESSAGING_TRANSPORT=rabbitmq"' in env_args
