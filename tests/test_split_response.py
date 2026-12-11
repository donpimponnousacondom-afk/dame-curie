from bot import DameCurieBot


def test_split_response_closes_and_reopens_code_fence_when_chunking():
    text = "```python\n" + ("print('x')\n" * 80) + "```"

    chunks = DameCurieBot._split_response(text, limit=180)

    assert len(chunks) > 1
    assert all(len(c) <= 188 for c in chunks)
    assert all(c.count("```") % 2 == 0 for c in chunks)
