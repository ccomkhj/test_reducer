import pytest

from test_reducer.config import Config, ConfigError


def test_detects_src_layout_and_skips_tests(tmp_path):
    for rel in ["src/pkg/__init__.py", "src/pkg/core.py", "src/pkg/tests/test_core.py",
                "src/pkg/conftest.py", "tests/test_x.py", "setup.py"]:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n")
    cfg = Config.load(tmp_path)
    assert cfg.source_roots() == ["src/pkg"]
    assert [p.relative_to(tmp_path).as_posix() for p in cfg.source_files()] == [
        "src/pkg/__init__.py", "src/pkg/core.py",
    ]


def test_pyproject_settings_and_validation(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.test-reducer]\nsource = "app.py"\nkeep-coverage = false\nexclude = ["gen_*.py"]\n'
    )
    cfg = Config.load(tmp_path, {"optimize": "time"})
    assert (cfg.source, cfg.keep_coverage, cfg.exclude, cfg.optimize) == (["app.py"], False, ["gen_*.py"], "time")

    (tmp_path / "pyproject.toml").write_text("[tool.test-reducer]\nsorce = 'typo'\n")
    with pytest.raises(ConfigError, match="sorce"):
        Config.load(tmp_path)


def test_run_help_states_each_default_once(capsys):
    from test_reducer.cli import main

    with pytest.raises(SystemExit):
        main(["run", "-h"])
    out = " ".join(capsys.readouterr().out.split())
    assert "(default: None)" not in out and ") (default:" not in out
    assert "(default: 5.0)" in out  # taken from Config, not restated
