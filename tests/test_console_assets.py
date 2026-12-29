"""统一对话页与后台面板的真实 HTTP 资源闭包。"""
from __future__ import annotations

from html.parser import HTMLParser
import re
from urllib.parse import urljoin, urlsplit

import httpx

from agent_harness.server import create_app
from agent_harness.config import AgentConfig
from tests.test_v2_api import listen, local_app


class Document(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = {}
        self.assets = []
        self.labels = set()

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if "id" in fields:
            assert fields["id"] not in self.ids
            self.ids[fields["id"]] = fields
        if "for" in fields:
            self.labels.add(fields["for"])
        if tag == "script":
            assert fields["type"] == "module"
            self.assets.append(fields["src"])
        if tag == "link" and fields.get("rel") == "stylesheet":
            self.assets.append(fields["href"])
        assert not any(name.startswith("on") for name in fields)


async def test_managed_page_local_module_closure_and_explicit_pairing(tmp_path):
    (tmp_path / "limiter").mkdir()
    app = local_app(tmp_path, tmp_path / "limiter")
    async with listen(app) as address, httpx.AsyncClient(base_url=address, trust_env=False) as http:
        response = (await http.get("/")).raise_for_status()
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "/api/v1/runs/stream" not in response.text
        assert (await http.get("/api/v2/runs")).status_code == 401
        doc = Document()
        doc.feed(response.text)
        assert doc.labels <= doc.ids.keys()
        assert doc.ids["pair-code"]["type"] == "password"
        assert "name" not in doc.ids["pair-code"] and doc.ids["pair-code"]["autocomplete"] == "off"
        assert "disabled" in doc.ids["managed-apply"] and "hidden" in doc.ids["write-grant"]
        assert "open" not in doc.ids["task-panel"] and "open" not in doc.ids["new-dialog"]
        assert {"composer", "messages", "tasks", "blocker"} <= doc.ids.keys()
        for url in ("/static/index.html", "/static/managed.html", "/static/managed.js", "/static/managed.css",
                    "/static/chat.html", "/login"):
            assert (await http.get(url)).status_code == 404
        pending = [urljoin(address, path) for path in doc.assets]
        fetched = set()
        while pending:
            url = pending.pop()
            if url in fetched:
                continue
            assert url.startswith(address + "/static/") and not urlsplit(url).query
            asset = (await http.get(url)).raise_for_status()
            fetched.add(url)
            if url.endswith(".css"):
                assert "text/css" in asset.headers["content-type"]
                continue
            assert "javascript" in asset.headers["content-type"]
            assert not re.search(r"\b(?:outerHTML|insertAdjacentHTML|localStorage)\b", asset.text)
            if url.endswith("/chat.js"):
                assert "sessionStorage.setItem('token'" not in asset.text
                assert asset.text.count(".innerHTML") == 1 and "template.innerHTML = row.formatted" in asset.text
            else:
                assert not re.search(r"\b(?:innerHTML|sessionStorage)\b", asset.text)
            pending.extend(urljoin(url, name) for name in re.findall(r"""from\s+['"]([^'"]+)['"]""", asset.text))
        assert set(doc.assets) == {"/static/chat.js", "/static/chat.css", "/static/tasks.css"}
        assert any(item.endswith("/tasks.js") for item in fetched)
        assert any(item.endswith("/timeline.js") for item in fetched)


async def test_v1_api_without_local_access_exposes_no_browser_or_chat_data(tmp_path):
    app = create_app(base_config=AgentConfig(), db_path=tmp_path / "history.db")
    async with listen(app) as address, httpx.AsyncClient(base_url=address, trust_env=False) as http:
        for path in ("/", "/static/index.html", "/api/conversations", "/api/v2/runs"):
            assert (await http.get(path)).status_code == 404
        assert (await http.get("/api/v1/benchmarks")).is_success
