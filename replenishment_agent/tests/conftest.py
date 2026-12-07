import pytest


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    """Tests never call a real AI model, even when GEMINI_API_KEY / ANTHROPIC_API_KEY is set on this machine.
    Tests that check the AI path pass a fake model or set LLM_PROVIDER themselves."""
    monkeypatch.setenv("LLM_PROVIDER", "none")
