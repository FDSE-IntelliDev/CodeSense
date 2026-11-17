"""The unified portal accepts discovered IDs, never arbitrary local paths."""

import json
from http.client import HTTPConnection
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from tests.unit.evaluation.test_evaluation_compare_viewer import _case, _report


def request(viewer, path, data=None, **headers):
    payload = json.dumps(data).encode() if data is not None else None
    req = Request(
        viewer.url + path, data=payload, headers={"Content-Type": "application/json", **headers}
    )
    with urlopen(req, timeout=5) as response:
        return json.loads(response.read())


def test_portal_http_discovers_loads_compares_and_handles_rewrites(tmp_path):
    from evaluation.viewer.server import UnifiedEvaluationViewer

    a = _report(tmp_path / "a.json", [_case("a")])
    _report(tmp_path / "b.json", [_case("b")])
    viewer = UnifiedEvaluationViewer.start(roots={"Test": tmp_path}, port=0)
    try:
        with urlopen(viewer.url, timeout=5) as response:
            assert "对比模式" in response.read().decode()
        reports = request(viewer, "api/reports")["reports"]
        ids = [item["id"] for item in reports]
        loaded = request(viewer, "api/load", {"ids": ids, "mode": "compare"})
        assert {item["query_id"] for item in loaded["snapshot"]["records"]} == {"a", "b"}
        ident = next(item["id"] for item in reports if item["path"] == "a.json")
        a.write_text('{"cases":')
        with pytest.raises(HTTPError) as exc:
            request(viewer, "api/load", {"ids": [ident], "mode": "single"})
        assert exc.value.code == 400
        assert "unavailable" in json.loads(exc.value.read())["error"]
        assert len(request(viewer, "api/reports")["reports"]) == 1
    finally:
        viewer.close()
        viewer.close()


@pytest.mark.parametrize(
    "payload",
    [None, [], {"path": "/etc/passwd"}, {"ids": [], "mode": "single"}, {"ids": [], "mode": []}],
)
def test_load_rejects_invalid_payloads(tmp_path, payload):
    from evaluation.viewer.server import UnifiedEvaluationViewer

    viewer = UnifiedEvaluationViewer.start(roots={"Empty": tmp_path}, port=0)
    try:
        # None here intentionally encodes JSON null rather than a GET request.
        req = Request(
            viewer.url + "api/load",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(HTTPError) as exc:
            urlopen(req, timeout=5)
        assert exc.value.code == 400
    finally:
        viewer.close()


def test_http_rejects_foreign_origin_host_and_unexpected_routes(tmp_path):
    from evaluation.viewer.server import UnifiedEvaluationViewer

    viewer = UnifiedEvaluationViewer.start(roots={"Empty": tmp_path}, port=0)
    try:
        for path, headers, expected in [
            ("api/reports", {"Origin": "https://foreign.example"}, 403),
            ("api/reports", {"Host": "foreign.example"}, 403),
            ("etc/passwd", {}, 404),
        ]:
            # A direct socket bypasses system proxy routing on foreign Host.
            address = urlsplit(viewer.url)
            connection = HTTPConnection(address.hostname, address.port, timeout=5)
            try:
                connection.request("GET", "/" + path, headers=headers)
                assert connection.getresponse().status == expected
            finally:
                connection.close()
    finally:
        viewer.close()
