"""Agent mode (server_tools) tests: real gateway + fake engine/SearXNG on local ports."""
import asyncio
import json
import time

import httpx
import pytest

from agent import AgentConfig, Blocked, check_public_url, html_to_text
from test_gateway import KEY_A, KEY_B, anyio_backend, fake, make_gw, post  # noqa: F401 (fixtures)

pytestmark = pytest.mark.anyio


def agent_body(mode, tools=("web_search",), client_tools=None, **extra):
    b = {"model": "m", "messages": [{"role": "user", "content": "question"}],
         "server_tools": list(tools), "fake_agent": mode, **extra}
    if client_tools:
        b["tools"] = client_tools
    return b


@pytest.fixture
def agw(make_gw, fake):
    def _make(**agent_kw):
        gw_kw = {k: agent_kw.pop(k) for k in ("global_concurrency", "per_key_concurrency") if k in agent_kw}
        return make_gw(agent=AgentConfig(searxng_url=fake.url, **agent_kw), **gw_kw)
    return _make


def chat_bodies(fake):
    return [b for b in fake.st["bodies"] if "messages" in b]


async def test_builtin_search_then_final_answer(agw, fake):
    gw = agw()
    r = await post(gw, agent_body("search"))
    assert r.status_code == 200, r.text
    d = r.json()
    content = d["choices"][0]["message"]["content"]
    assert content.startswith("ANSWER: ") and "Example Result" in content and "the answer is 42" in content
    assert '<tool_output tool="web_search" trust="untrusted">' in content
    assert d["server_tools"]["steps"] == 2 and d["server_tools"]["calls"][0]["ok"] is True
    assert d["usage"]["total_tokens"] == 30                      # summed over both model calls
    first = chat_bodies(fake)[0]
    assert "server_tools" not in first                            # stripped before the engine
    assert first["messages"][0]["role"] == "system" and "untrusted" in first["messages"][0]["content"]
    assert [t["function"]["name"] for t in first["tools"]] == ["web_search"]
    assert fake.st["searches"] == ["q"]


async def test_client_tool_call_is_returned_to_client(agw, fake):
    gw = agw()
    my_tool = {"type": "function", "function": {"name": "my_tool", "parameters": {"type": "object"}}}
    r = await post(gw, agent_body("client", tools=["web_search"], client_tools=[my_tool]))
    d = r.json()
    assert r.status_code == 200
    assert [c["function"]["name"] for c in d["choices"][0]["message"]["tool_calls"]] == ["my_tool"]
    assert d["server_tools"]["steps"] == 1 and fake.st["searches"] == []
    sent = [t["function"]["name"] for t in chat_bodies(fake)[0]["tools"]]
    assert sent == ["my_tool", "web_search"]


async def test_mixed_calls_return_only_client_tools(agw, fake):
    gw = agw()
    my_tool = {"type": "function", "function": {"name": "my_tool", "parameters": {"type": "object"}}}
    d = (await post(gw, agent_body("mixed", tools=["web_search"], client_tools=[my_tool]))).json()
    assert [c["function"]["name"] for c in d["choices"][0]["message"]["tool_calls"]] == ["my_tool"]


async def test_step_budget_is_enforced(agw, fake):
    gw = agw(max_steps=3)
    r = await post(gw, agent_body("always"))
    d = r.json()
    assert r.status_code == 200
    bodies = chat_bodies(fake)
    assert len(bodies) == 4                                       # 3 tool steps + 1 forced final
    assert "tools" not in bodies[-1]                              # final call offers no tools
    assert "budget" in bodies[-1]["messages"][-1]["content"]
    assert "tool_calls" not in d["choices"][0]["message"]
    assert d["choices"][0]["finish_reason"] == "length"
    assert len(fake.st["searches"]) == 3


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/v1/models", "http://localhost:8080/status", "http://10.0.0.5/",
    "http://192.168.1.1/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/",
    "http://0.0.0.0/", "http://100.67.98.112/", "file:///etc/passwd", "ftp://example.com/",
    "http://user:pw@example.com/",
])
async def test_ssrf_guard_blocks_private_and_odd_urls(url):
    with pytest.raises(Blocked):
        await check_public_url(url)


async def test_ssrf_guard_allows_public_ip():
    assert await check_public_url("https://1.1.1.1/") == "https://1.1.1.1/"


async def test_tool_error_goes_back_to_model(agw, fake):
    gw = agw()                                                    # allow_private=False
    d = (await post(gw, agent_body("fetch", tools=["fetch_url"], fake_url=f"{fake.url}/page"))).json()
    content = d["choices"][0]["message"]["content"]
    assert "ERROR: Blocked" in content and "non-public address" in content
    assert d["server_tools"]["calls"][0]["ok"] is False


async def test_bad_tool_arguments_go_back_to_model(agw, fake):
    d = (await post(agw(), agent_body("badargs"))).json()
    assert "ERROR: ValueError: arguments are not valid JSON" in d["choices"][0]["message"]["content"]


async def test_fetch_url_returns_readable_text(agw, fake):
    gw = agw(allow_private=True)
    d = (await post(gw, agent_body("fetch", tools=["fetch_url"], fake_url=f"{fake.url}/page"))).json()
    content = d["choices"][0]["message"]["content"]
    assert "Hello page" in content and "Title: T" in content and "evil()" not in content


async def test_no_gpu_slot_held_while_tool_runs(agw, fake):
    gw = agw(global_concurrency=1, per_key_concurrency=3)
    t0 = time.monotonic()
    agent = asyncio.create_task(post(gw, agent_body("slow")))     # search takes 1.0 s
    await asyncio.sleep(0.4)
    assert gw.gw.stats["active"] == 0                             # tool running, no slot held
    r = await post(gw, {"model": "m", "messages": [{"role": "user", "content": "hi"}]}, KEY_B)
    assert r.status_code == 200 and time.monotonic() - t0 < 0.9  # got the only slot meanwhile
    assert not agent.done()
    assert (await agent).status_code == 200


async def test_view_image_uses_a_vision_call(agw, fake):
    gw = agw()
    img = "data:image/png;base64,iVBORw0KGgo="
    d = (await post(gw, agent_body("image", tools=["view_image"], fake_url=img))).json()
    assert "saw a blue circle" in d["choices"][0]["message"]["content"]
    vision = [b for b in chat_bodies(fake) if isinstance(b["messages"][-1]["content"], list)]
    assert vision and vision[0]["messages"][-1]["content"][0]["image_url"]["url"] == img


async def test_streaming_client_gets_sse(agw, fake):
    gw = agw()
    async with httpx.AsyncClient(base_url=gw.url, timeout=30) as c:
        r = await c.post("/v1/chat/completions", json=agent_body("search", stream=True),
                         headers={"Authorization": f"Bearer {KEY_A}"})
    assert r.headers["content-type"].startswith("text/event-stream")
    lines = [l[6:] for l in r.text.splitlines() if l.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    first = json.loads(lines[0])
    assert first["choices"][0]["delta"]["content"].startswith("ANSWER: ")
    assert all(b.get("stream") is False for b in chat_bodies(fake))


async def test_unknown_server_tool_is_400(agw):
    r = await post(agw(), agent_body("search", tools=["shell"]))
    assert r.status_code == 400 and "server_tools" in r.text


async def test_tool_output_cannot_close_its_wrapper(agw, fake, monkeypatch):
    gw = agw(tool_chars=50)
    d = (await post(gw, agent_body("search"))).json()
    c = d["choices"][0]["message"]["content"]
    assert "[truncated:" in c and c.count("</tool_output>") == 1


def test_html_to_text_drops_scripts():
    title, text = html_to_text("<title>X</title><style>a{}</style><p>one</p><p>two</p><script>x</script>")
    assert title == "X" and "one" in text and "two" in text and "x" not in text.replace("X", "")
