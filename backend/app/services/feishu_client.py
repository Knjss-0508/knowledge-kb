"""飞书开放平台 HTTP 客户端（tenant token）。

仅封装一期需要的接口：Wiki 节点解析、电子表格元数据、区间读取、区间写入、追加行。
不依赖 lark-cli / Node；生产环境把应用加入 Wiki 空间成员并配置 app_id/app_secret。
"""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlsplit

import httpx

from app.core.config import settings


class FeishuApiError(RuntimeError):
    """飞书接口返回非 0 code 或网络/鉴权失败。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        status_code: int | None = None,
        path: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.path = path


class FeishuClient:
    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        base_url: str = "https://open.feishu.cn",
        timeout: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._http = http_client or httpx.Client(
            timeout=httpx.Timeout(timeout),
            base_url=self.base_url,
        )
        self._token: str = ""
        self._token_expires_at: float = 0.0
        self._sheet_cache: dict[str, dict[str, dict]] = {}

    # ---- 基础请求 ----
    def _ensure_token(self) -> str:
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        response = self._http.post(
            "/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        payload = self._payload(response, "/open-apis/auth/v3/tenant_access_token/internal")
        token = str(payload.get("tenant_access_token") or "")
        if not token:
            raise FeishuApiError(
                "飞书 tenant_access_token 获取失败，请检查 app_id/app_secret。",
                path="/open-apis/auth/v3/tenant_access_token/internal",
            )
        expire = int(payload.get("expire") or 7200)
        self._token = token
        self._token_expires_at = time.time() + max(60, expire)
        return token

    def _payload(self, response: httpx.Response, path: str) -> dict:
        try:
            body = response.json()
        except ValueError as exc:
            raise FeishuApiError(
                "飞书接口返回的不是 JSON。", status_code=response.status_code, path=path
            ) from exc
        code = body.get("code")
        if response.status_code >= 400 or code not in (0, None):
            raise FeishuApiError(
                str(body.get("msg") or body.get("message") or "飞书接口调用失败"),
                code=code,
                status_code=response.status_code,
                path=path,
            )
        data = body.get("data")
        return data if isinstance(data, dict) else body

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        retry: int = 3,
    ) -> dict:
        token = self._ensure_token()
        headers = {"Authorization": f"Bearer {token}"}
        last_error: FeishuApiError | None = None
        for attempt in range(retry):
            try:
                response = self._http.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = FeishuApiError(
                        "飞书接口繁忙，请稍后重试。",
                        status_code=response.status_code,
                        path=path,
                    )
                    if attempt + 1 < retry:
                        time.sleep(min(4.0, 0.5 * (2**attempt)))
                        continue
                    raise last_error
                return self._payload(response, path)
            except httpx.HTTPError as exc:
                last_error = FeishuApiError(
                    "飞书接口网络异常，请稍后重试。", path=path
                )
                if attempt + 1 < retry:
                    time.sleep(min(4.0, 0.5 * (2**attempt)))
                    continue
                raise last_error from exc
        raise last_error or FeishuApiError("飞书接口调用失败。", path=path)

    # ---- Wiki ----
    @staticmethod
    def wiki_token_from_url(value: str) -> str:
        text = (value or "").strip()
        if not text:
            return ""
        if "://" not in text:
            return text
        parts = urlsplit(text)
        segments = [part for part in parts.path.split("/") if part]
        if "wiki" in segments:
            index = segments.index("wiki")
            if index + 1 < len(segments):
                return segments[index + 1]
            query = parse_qs(parts.query)
            return (query.get("node_token") or [""])[0]
        return segments[-1] if segments else ""

    def get_wiki_node(self, wiki_token: str) -> dict:
        data = self.request(
            "GET",
            "/open-apis/wiki/v2/spaces/get_node",
            params={"token": wiki_token, "obj_type": "wiki"},
        )
        node = data.get("node") if isinstance(data.get("node"), dict) else data
        if not isinstance(node, dict) or not node.get("obj_token"):
            raise FeishuApiError("飞书 Wiki 节点解析失败。", path="wiki/get_node")
        return node

    def list_wiki_children(self, wiki_url: str) -> list[dict]:
        node = self.get_wiki_node(self.wiki_token_from_url(wiki_url))
        results, page_token, seen = [], "", set()
        while True:
            params = {"parent_node_token": node["node_token"], "page_size": 50}
            if page_token:
                params["page_token"] = page_token
            data = self.request("GET", f"/open-apis/wiki/v2/spaces/{node['space_id']}/nodes", params=params)
            results.extend(data.get("items") or [])
            if not data.get("has_more"):
                return results
            page_token = data.get("page_token")
            if not page_token or page_token in seen:
                raise FeishuApiError("飞书目录分页不完整，已停止发现。")
            seen.add(page_token)

    # ---- 电子表格 ----
    def get_spreadsheet_sheets(self, spreadsheet_token: str) -> list[dict]:
        if spreadsheet_token in self._sheet_cache:
            return list(self._sheet_cache[spreadsheet_token].values())
        data = self.request(
            "GET",
            f"/open-apis/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query",
        )
        sheets = data.get("sheets") if isinstance(data.get("sheets"), list) else []
        if not sheets:
            raise FeishuApiError(
                "飞书电子表格没有可读取的工作表。", path="sheets/sheets_query"
            )
        cache: dict[str, dict] = {}
        for sheet in sheets:
            sheet_id = str(sheet.get("sheet_id") or "")
            if sheet_id:
                cache[sheet_id] = sheet
        self._sheet_cache[spreadsheet_token] = cache
        return sheets

    def resolve_sheet(self, spreadsheet_token: str, sheet_name: str) -> dict:
        sheets = self.get_spreadsheet_sheets(spreadsheet_token)
        for sheet in sheets:
            if str(sheet.get("title") or "") == sheet_name:
                return sheet
            if str(sheet.get("sheet_id") or "") == sheet_name:
                return sheet
        raise FeishuApiError(
            f"飞书中未找到工作表“{sheet_name}”。", path="sheets/sheets_query"
        )

    def resolve_wiki_sheet(
        self, wiki_url: str, sheet_name: str
    ) -> tuple[str, str, dict]:
        text = (wiki_url or "").strip()
        parts = urlsplit(text)
        if "/sheets/" in parts.path:
            spreadsheet_token = self.wiki_token_from_url(text)
            sheet = self.resolve_sheet(spreadsheet_token, sheet_name)
            return (
                spreadsheet_token,
                str(sheet.get("sheet_id") or ""),
                {"obj_type": "sheet", "obj_token": spreadsheet_token},
            )
        node = self.get_wiki_node(self.wiki_token_from_url(text))
        if str(node.get("obj_type") or "") != "sheet":
            raise FeishuApiError(
                "目标 Wiki 节点不是电子表格；当前一期只支持 sheet。",
                path="wiki/get_node",
            )
        spreadsheet_token = str(node.get("obj_token") or "")
        sheet = self.resolve_sheet(spreadsheet_token, sheet_name)
        return spreadsheet_token, str(sheet.get("sheet_id") or ""), node

    def read_range(
        self,
        spreadsheet_token: str,
        sheet_id: str,
        cell_range: str = "A1:ZZ5000",
    ) -> list[list]:
        data = self.request(
            "GET",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values/{sheet_id}!{cell_range}",
            params={
                "valueRenderOption": "ToString",
                "dateTimeRenderOption": "FormattedString",
            },
        )
        value_range = data.get("valueRange") if isinstance(data.get("valueRange"), dict) else {}
        values = value_range.get("values")
        return values if isinstance(values, list) else []

    def read_table(self, spreadsheet_token: str, sheet_id: str, *, max_rows: int) -> list[list]:
        # 按实际网格分段读取，不用“遇到空行”判断结束，避免中间空行后漏读。
        self._sheet_cache.pop(spreadsheet_token, None)
        sheet = self.resolve_sheet(spreadsheet_token, sheet_id)
        grid = sheet.get("grid_properties") or {}
        row_count = int(grid.get("row_count") or 0)
        if row_count < 1:
            raise FeishuApiError("工作表缺少网格容量信息，不能确认读取完整性。")
        column_count = int(grid.get("column_count") or 52)
        if not 1 <= column_count <= 512:
            raise FeishuApiError("工作表列数超过当前读取范围，请将知识工作表控制在 512 列以内。")
        letters, number = "", column_count
        while number:
            number, remainder = divmod(number - 1, 26)
            letters = chr(65 + remainder) + letters
        values = []
        for start in range(1, row_count + 1, 500):
            end = min(start + 499, row_count)
            page = self.read_range(spreadsheet_token, sheet_id, f"A{start}:{letters}{end}")
            values.extend(page + [[] for _ in range(end - start + 1 - len(page))])
        while values and not any(str(cell or "").strip() for cell in values[-1]):
            values.pop()
        if sum(any(str(c or "").strip() for c in row) for row in values[1:]) > max_rows:
            raise FeishuApiError("知识行数超过同步上限，已阻止截断同步。")
        return values

    def write_range(
        self,
        spreadsheet_token: str,
        sheet_id: str,
        cell_range: str,
        values: list[list],
    ) -> dict:
        target = f"{sheet_id}!{cell_range}"
        data = self.request(
            "PUT",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values",
            json_body={"valueRange": {"range": target, "values": values}},
            retry=1,
        )
        updated = str(data.get("updatedRange") or "")
        if updated and updated != target:
            raise FeishuApiError(
                "飞书写入返回的区间与目标不一致，已停止回填。",
                path="sheets/values_put",
            )
        return data

    def append_row(
        self,
        spreadsheet_token: str,
        sheet_id: str,
        values: list,
        *,
        header_range: str = "A1:AZ1",
    ) -> dict:
        return self.request(
            "POST",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values_append",
            params={"insertDataOption": "INSERT_ROWS"},
            json_body={
                "valueRange": {
                    "range": f"{sheet_id}!{header_range}",
                    "values": [values],
                }
            },
            retry=1,
        )


_client: FeishuClient | None = None


def get_feishu_client() -> FeishuClient:
    global _client
    if settings.FEISHU_MOCK_ENABLED:
        from app.services.feishu_mock import get_mock_client

        return get_mock_client()  # type: ignore[return-value]
    if _client is None:
        _client = FeishuClient(
            settings.FEISHU_APP_ID,
            settings.FEISHU_APP_SECRET,
            base_url=settings.FEISHU_API_BASE_URL,
            timeout=settings.FEISHU_TIMEOUT_SECONDS,
        )
    return _client


def set_feishu_client(client: FeishuClient | None) -> None:
    """测试注入用；生产不要调用。"""

    global _client
    _client = client
