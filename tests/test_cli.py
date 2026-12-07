"""The .env handling: the MCP token must be the same for the server and for TrueForge."""
import os

from prg import cli


def test_later_env_line_wins_and_exported_wins(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("PRG_MCP_TOKEN=\nA=1\nPRG_MCP_TOKEN=abcdefghijklmnopqrstuvwx\n")
    monkeypatch.delenv("PRG_MCP_TOKEN", raising=False)
    monkeypatch.setenv("A", "exported")
    cli.load_env(env)
    assert os.environ["PRG_MCP_TOKEN"] == "abcdefghijklmnopqrstuvwx"
    assert os.environ["A"] == "exported"


def test_token_fills_the_empty_line_once(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("MODEL_API_KEY=x\nPRG_MCP_TOKEN=\n")
    monkeypatch.setattr(cli, "ENV_FILE", env)
    monkeypatch.delenv("PRG_MCP_TOKEN", raising=False)
    token = cli.ensure_token()
    assert env.read_text().count("PRG_MCP_TOKEN=") == 1 and f"PRG_MCP_TOKEN={token}" in env.read_text()
    monkeypatch.delenv("PRG_MCP_TOKEN")
    cli.load_env(env)
    assert cli.ensure_token() == token


def test_reset_clears_mock_systems_only(tmp_path, monkeypatch):
    from prg import cli, service
    monkeypatch.setattr(service, "VAR", tmp_path)
    for name in ("runs/run-1", "mock_bank", "outbox/run-1", "trueforge", "eval/1"):
        (tmp_path / name).mkdir(parents=True)
    cli.reset()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["eval", "trueforge"]


def test_check_text_lists_every_invoice_held_first():
    from prg import rules, service
    text = cli.check_text(rules.run(service.HOME / "samples" / "03_fraud_and_duplicates"))
    assert "PAY     4 invoice(s)   ₹272644.00" in text and "HOLD    3 invoice(s)   ₹79414.00" in text
    assert "BANK DETAILS CHANGED: V002" in text
    rows = [line.split()[0] for line in text.splitlines() if line.startswith(("PAY ", "HOLD "))][2:]
    assert rows == ["HOLD"] * 3 + ["PAY"] * 4


def test_check_text_pack_error():
    from prg import rules, service
    text = cli.check_text(rules.run(service.HOME / "tests" / "cases" / "11_wrong_pack_shape"))
    assert "PACK ERROR" in text and "qty_billed" in text
