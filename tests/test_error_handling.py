"""오류 대응 경로 단위 테스트: 재시도 정책, 멱등성 차등, 메시지 분할, 진입점 중단 정책."""
import unittest
from unittest.mock import patch, MagicMock

import requests

from manage_notion_package import notion_api, telegram, init
from manage_notion_package.Myerror import NotionApiError

DATELIST = ["Mon", "Tue", "Wed", "Thur", "Fri", "Sat", "Sun"]


def make_response(status_code=200, json_data=None, headers=None, text=""):
    """테스트용 requests.Response 목 객체."""
    response = MagicMock()
    response.status_code = status_code
    response.headers = headers or {}
    if json_data is not None:
        response.json.return_value = json_data
    else:
        response.json.side_effect = ValueError("no json")
    response.text = text
    return response


def make_routine_page(name: str, target: int, checks: list[bool]) -> dict:
    props = {
        "이름": {"title": [{"plain_text": name}]},
        "목표 개수": {"number": target},
        "완료 여부": {"formula": {"boolean": all(checks[:target])}},
    }
    for i, day in enumerate(DATELIST):
        props[day] = {"checkbox": checks[i]}
    return {"id": f"page-{name}", "properties": props}


ROUTINE_PAGES = [
    make_routine_page("운동", 7, [True] * 5 + [False] * 2),
    make_routine_page("독서", 5, [True] * 3 + [False] * 4),
]
MEDICINE_PAGES = [
    make_routine_page("비타민D", 7, [True] * 7),
    make_routine_page("오메가3", 7, [True] * 6 + [False]),
]
ACHIEVEMENT_PAGES = [{
    "id": "achi-1",
    "properties": {
        "주차": {"type": "title", "title": [{"text": {"content": "9월 셋째 주"}}]},
        "달성률": {"type": "number", "number": 0.5},
    },
}]


class TestFullJitterDelay(unittest.TestCase):
    """_full_jitter_delay: AWS Full Jitter 범위 검증."""

    def test_delay_within_bounds(self):
        for attempt in range(8):
            upper = min(notion_api.BACKOFF_CAP, notion_api.BACKOFF_BASE * (2 ** attempt))
            for _ in range(50):
                delay = notion_api._full_jitter_delay(attempt)
                self.assertGreaterEqual(delay, 0.0)
                self.assertLessEqual(delay, upper)

    def test_capped_at_backoff_cap(self):
        for _ in range(50):
            self.assertLessEqual(notion_api._full_jitter_delay(10), notion_api.BACKOFF_CAP)


@patch("manage_notion_package.notion_api.logger")
@patch("manage_notion_package.notion_api.time")
@patch("manage_notion_package.notion_api.requests.request")
class TestRequestRetryPolicy(unittest.TestCase):
    """_request_with_retry: 상태 코드/예외 유형별 재시도 정책 검증."""

    def test_429_uses_retry_after_header(self, mock_requests, mock_time, mock_logger):
        """429 → Retry-After 헤더 값으로 대기 후 재시도, 성공 시 정상 반환."""
        mock_requests.side_effect = [
            make_response(429, headers={"Retry-After": "2"}),
            make_response(429, headers={"Retry-After": "3"}),
            make_response(200, json_data={"ok": True}),
        ]
        response = notion_api._request_with_retry(
            "POST", "https://api.notion.com/v1/databases/x/query",
            {"page_size": 100}, is_idempotent=True, desc="query",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_requests.call_count, 3)
        sleeps = [c.args[0] for c in mock_time.sleep.call_args_list]
        self.assertEqual(sleeps, [2.0, 3.0])

    def test_429_exhaustion_raises_after_max_retries(self, mock_requests, mock_time, mock_logger):
        """429 지속 → 총 4회(1+3) 시도 후 NotionApiError 발생."""
        mock_requests.side_effect = lambda *a, **k: make_response(
            429, headers={"Retry-After": "1"},
        )
        with self.assertRaises(NotionApiError) as ctx:
            notion_api._request_with_retry(
                "POST", "https://api.notion.com/v1/databases/x/query",
                {}, is_idempotent=True, desc="query",
            )
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(mock_requests.call_count, notion_api.MAX_RETRIES + 1)

    def test_400_no_retry(self, mock_requests, mock_time, mock_logger):
        """400 → 재시도 없이 즉시 실패."""
        mock_requests.side_effect = lambda *a, **k: make_response(
            400, json_data={"object": "error", "code": "validation_error", "message": "bad"},
        )
        with self.assertRaises(NotionApiError):
            notion_api._request_with_retry(
                "POST", "https://api.notion.com/v1/pages",
                {}, is_idempotent=False, desc="create_page",
            )
        self.assertEqual(mock_requests.call_count, 1)

    def test_500_idempotent_retried(self, mock_requests, mock_time, mock_logger):
        """500 → 멱등 요청(query)은 재시도 후 성공."""
        mock_requests.side_effect = [
            make_response(500, json_data={"code": "internal_server_error", "message": "oops"}),
            make_response(200, json_data={"ok": True}),
        ]
        response = notion_api._request_with_retry(
            "POST", "https://api.notion.com/v1/databases/x/query",
            {}, is_idempotent=True, desc="query",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_requests.call_count, 2)

    def test_500_non_idempotent_not_retried(self, mock_requests, mock_time, mock_logger):
        """500 → 비멱등(POST create_page)은 중복 생성 위험으로 재시도 금지."""
        mock_requests.side_effect = lambda *a, **k: make_response(
            500, json_data={"code": "internal_server_error", "message": "oops"},
        )
        with self.assertRaises(NotionApiError):
            notion_api.create_page({"properties": {}}, "db-id")
        self.assertEqual(mock_requests.call_count, 1)

    def test_read_timeout_non_idempotent_not_retried(self, mock_requests, mock_time, mock_logger):
        """읽기 타임아웃 → 비멱등(POST)은 처리 여부 불명확하므로 재시도 금지."""
        mock_requests.side_effect = requests.exceptions.ReadTimeout("read timeout")
        with self.assertRaises(requests.exceptions.ReadTimeout):
            notion_api.create_page({"properties": {}}, "db-id")
        self.assertEqual(mock_requests.call_count, 1)

    def test_read_timeout_idempotent_retried(self, mock_requests, mock_time, mock_logger):
        """읽기 타임아웃 → 멱등(PATCH)은 재시도 후 성공."""
        mock_requests.side_effect = [
            requests.exceptions.ReadTimeout("read timeout"),
            make_response(200, json_data={"ok": True}),
        ]
        response = notion_api.update_page("page-id-1234", {"Mon": {"checkbox": False}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_requests.call_count, 2)

    def test_connection_error_retried_even_for_post(self, mock_requests, mock_time, mock_logger):
        """연결 실패(전송 전) → 비멱등(POST)도 안전하게 재시도."""
        mock_requests.side_effect = [
            requests.exceptions.ConnectionError("connection refused"),
            make_response(200, json_data={"ok": True}),
        ]
        response = notion_api.create_page({"properties": {}}, "db-id")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_requests.call_count, 2)

    def test_timeout_passed_to_requests(self, mock_requests, mock_time, mock_logger):
        """모든 호출에 timeout이 명시되어야 한다 (무한 대기 방지)."""
        mock_requests.return_value = make_response(200, json_data={})
        notion_api.update_page("page-id-1234", {"Mon": {"checkbox": False}})
        self.assertEqual(
            mock_requests.call_args.kwargs["timeout"], notion_api.REQUEST_TIMEOUT,
        )

    def test_retry_after_body_fallback(self, mock_requests, mock_time, mock_logger):
        """Retry-After 헤더 없으면 body additional_data.retry_after 사용."""
        response = make_response(429, json_data={"additional_data": {"retry_after": "5"}})
        delay = notion_api._retry_after_seconds(response, attempt=0)
        self.assertEqual(delay, 5.0)


@patch("manage_notion_package.notion_api.logger")
@patch("manage_notion_package.notion_api.requests.request")
class TestGetPagesErrorPaths(unittest.TestCase):
    """get_pages: 실패 시 빈 리스트가 아닌 예외 전파 (데이터 오염 방지)."""

    def test_api_error_response_raises(self, mock_requests, mock_logger):
        """200이 아닌 에러 응답 → 예외 발생 (빈 리스트 반환 금지)."""
        mock_requests.side_effect = lambda *a, **k: make_response(
            401, json_data={"object": "error", "code": "unauthorized", "message": "bad token"},
        )
        with self.assertRaises(NotionApiError):
            notion_api.get_pages("abcdefgh1234")

    def test_invalid_json_raises(self, mock_requests, mock_logger):
        """JSON 파싱 실패 → 예외 발생 (크래시가 아닌 명시적 실패)."""
        mock_requests.return_value = make_response(200)  # json() → ValueError
        with self.assertRaises(NotionApiError):
            notion_api.get_pages("abcdefgh1234")

    def test_error_object_in_200_raises(self, mock_requests, mock_logger):
        """200 + object=error (방어 케이스) → 예외 발생."""
        mock_requests.return_value = make_response(
            200, json_data={"object": "error", "code": "unauthorized", "message": "weird"},
        )
        with self.assertRaises(NotionApiError):
            notion_api.get_pages("abcdefgh1234")

    def test_empty_database_id_raises(self, mock_requests, mock_logger):
        """database_id 없음 → 즉시 예외."""
        with self.assertRaises(NotionApiError):
            notion_api.get_pages(None)
        mock_requests.assert_not_called()

    def test_pagination_with_cursor(self, mock_requests, mock_logger):
        """has_more → next_cursor로 페이지네이션 (기존 동작 유지)."""
        mock_requests.side_effect = [
            make_response(200, json_data={
                "results": [{"id": "p1"}], "has_more": True, "next_cursor": "cursor-1",
            }),
            make_response(200, json_data={"results": [{"id": "p2"}], "has_more": False}),
        ]
        results = notion_api.get_pages("abcdefgh1234")
        self.assertEqual([r["id"] for r in results], ["p1", "p2"])
        second_payload = mock_requests.call_args_list[1].kwargs["json"]
        self.assertEqual(second_payload["start_cursor"], "cursor-1")

    def test_pagination_failure_raises_no_partial(self, mock_requests, mock_logger):
        """페이지네이션 중간 실패 → 부분 데이터 반환 금지, 예외 발생."""
        mock_requests.side_effect = [
            make_response(200, json_data={
                "results": [{"id": "p1"}], "has_more": True, "next_cursor": "cursor-1",
            }),
            requests.exceptions.ConnectionError("mid-pagination failure"),
            requests.exceptions.ConnectionError("mid-pagination failure"),
            requests.exceptions.ConnectionError("mid-pagination failure"),
            requests.exceptions.ConnectionError("mid-pagination failure"),
        ]
        with self.assertRaises(requests.exceptions.ConnectionError):
            notion_api.get_pages("abcdefgh1234")


class TestSplitHtmlMessage(unittest.TestCase):
    """split_html_message: 4096자 초과 시 HTML 태그 보존 분할."""

    def test_short_message_single_chunk(self):
        text = "<b>짧은 메시지</b>"
        self.assertEqual(telegram.split_html_message(text), [text])

    def test_long_message_chunks_within_limit(self):
        text = "\n".join(f"줄 {i}" for i in range(2000))
        chunks = telegram.split_html_message(text, limit=100)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 100)

    def test_blockquote_tag_preserved_across_chunks(self):
        """여러 줄에 걸친 <blockquote> → 각 조각에서 태그가 열림/닫힘 균형 유지."""
        original = "<blockquote>" + "\n".join(f"명언 줄 {i}" for i in range(100)) + "</blockquote>"
        chunks = telegram.split_html_message(original, limit=200)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 200)
            self.assertEqual(chunk.count("<blockquote>"), chunk.count("</blockquote>"))
        ## 내용 유지 확인 (경계에서 추가된 태그 제거 시 원문과 동일)
        combined = "".join(chunks).replace("<blockquote>", "").replace("</blockquote>", "")
        self.assertEqual(combined, original.replace("<blockquote>", "").replace("</blockquote>", ""))

    def test_multi_tag_lines_preserved(self):
        """태그가 같은 줄에서 열고 닫히는 일반 리포트 구조도 안전 분할."""
        original = "\n".join(f"<b>항목 {i}</b> <code>{i*10}%</code>" for i in range(200))
        chunks = telegram.split_html_message(original, limit=300)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 300)
            for tag in ("b", "code"):
                self.assertEqual(chunk.count(f"<{tag}>"), chunk.count(f"</{tag}>"))

    def test_oversized_single_line_force_split(self):
        """한 줄이 limit 초과 → 경고 후 강제 분할 (최후 수단)."""
        with patch("manage_notion_package.telegram.logger") as mock_logger:
            chunks = telegram.split_html_message("x" * 500, limit=100)
            mock_logger.warning.assert_called_once()
        self.assertGreaterEqual(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 100)


class TestCategorizeSafety(unittest.TestCase):
    """categorize_medicine_by_completion: 비정상 페이지가 있어도 크래시 없음."""

    def test_missing_title_skipped(self):
        pages = [{"properties": {"목표 개수": {"number": 7}}}]
        stats = telegram.categorize_medicine_by_completion(pages)
        self.assertEqual(stats["perfect"], [])
        self.assertEqual(stats["medicine_count"], 1)

    def test_missing_day_property_treated_false(self):
        ## Wed 프로퍼티가 없는 페이지 → KeyError 없이 False 처리
        props = {"이름": {"title": [{"plain_text": "비타민"}]}, "목표 개수": {"number": 2}}
        for day in ["Mon", "Tue"]:
            props[day] = {"checkbox": True}
        stats = telegram.categorize_medicine_by_completion([{"properties": props}])
        self.assertEqual(stats["total_taken"], 2)  # Mon+Tue만 인정

    def test_normal_pages_unchanged(self):
        stats = telegram.categorize_medicine_by_completion(MEDICINE_PAGES)
        self.assertEqual(stats["perfect"], ["비타민D"])
        self.assertEqual(stats["good"], ["오메가3"])


@patch("manage_notion_package.telegram.logger")
@patch("manage_notion_package.telegram.requests.post")
class TestSendMessageFallback(unittest.TestCase):
    """send_message: HTML 400 실패 시 플레인 텍스트 폴백."""

    @staticmethod
    def _ok_response():
        response = MagicMock(status_code=200)
        response.raise_for_status.return_value = None
        return response

    def _bad_response(self):
        response = MagicMock(status_code=400)
        response.text = "Bad Request: can't parse entities"
        error = requests.exceptions.HTTPError("400 Client Error")
        error.response = response
        response.raise_for_status.side_effect = error
        return response

    def test_400_falls_back_to_plain_text(self, mock_requests, mock_logger):
        mock_requests.side_effect = [self._bad_response(), self._ok_response()]
        telegram.send_message("<b>테스트</b>")
        self.assertEqual(mock_requests.call_count, 2)
        second_payload = mock_requests.call_args_list[1].kwargs["json"]
        self.assertEqual(second_payload["parse_mode"], "")
        self.assertEqual(second_payload["text"], "테스트")

    def test_non_400_error_reraised(self, mock_requests, mock_logger):
        response = MagicMock(status_code=403)
        response.text = "Forbidden"
        error = requests.exceptions.HTTPError("403")
        error.response = response
        response.raise_for_status.side_effect = error
        mock_requests.return_value = response
        with self.assertRaises(requests.exceptions.HTTPError):
            telegram.send_message("메시지")
        self.assertEqual(mock_requests.call_count, 1)

    def test_short_message_single_post(self, mock_requests, mock_logger):
        mock_requests.return_value = self._ok_response()
        telegram.send_message("한 줄 메시지")
        self.assertEqual(mock_requests.call_count, 1)


@patch("main_with_telegram.logger")
@patch("main_with_telegram.telegram.send_message")
@patch("main_with_telegram.telegram.create_weekly_report", return_value="리포트")
@patch("main_with_telegram.util.get_today_week_name", return_value="9월 셋째 주")
@patch("main_with_telegram.notion_api")
@patch("main_with_telegram.achievement_tracker")
class TestMainWorkflowPolicy(unittest.TestCase):
    """main(): 조회 실패/빈 DB 중단 정책 및 정상 워크플로우 검증."""

    @staticmethod
    def _mock_pages(mock_notion):
        def fake_get_pages(database_id, num_pages=None):
            return {
                init.PAST_DATABASE_ID: [{"id": "past-1"}],
                init.DATABASE_ID: ROUTINE_PAGES,
                init.ACHIEVEMENT_DATABASE_ID: ACHIEVEMENT_PAGES,
                init.MEDICINE_DATABASE_ID: MEDICINE_PAGES,
            }.get(database_id, [])
        mock_notion.get_pages.side_effect = fake_get_pages

    def test_fetch_failure_exits_with_alert(self, mock_tracker, mock_notion, mock_week,
                                            mock_report, mock_send, mock_logger):
        """조회 실패 → 로그(Telegram 알림 경유) 후 exit(1)."""
        mock_notion.get_pages.side_effect = NotionApiError("재시도 소진")
        import main_with_telegram
        with self.assertRaises(SystemExit) as ctx:
            main_with_telegram.main()
        self.assertEqual(ctx.exception.code, 1)
        mock_logger.error.assert_called_once()

    def test_empty_routine_pages_exits(self, mock_tracker, mock_notion, mock_week,
                                       mock_report, mock_send, mock_logger):
        """루틴 0개 → 달성률 0% 오기록 방지를 위해 exit(1)."""
        def fake_get_pages(database_id, num_pages=None):
            return {
                init.PAST_DATABASE_ID: [{"id": "past-1"}],
                init.DATABASE_ID: [],  # 루틴 DB 비어있음
                init.ACHIEVEMENT_DATABASE_ID: ACHIEVEMENT_PAGES,
                init.MEDICINE_DATABASE_ID: MEDICINE_PAGES,
            }.get(database_id, [])
        mock_notion.get_pages.side_effect = fake_get_pages
        import main_with_telegram
        with self.assertRaises(SystemExit) as ctx:
            main_with_telegram.main()
        self.assertEqual(ctx.exception.code, 1)
        mock_logger.error.assert_called_once()
        ## 데이터 조작 함수는 호출되지 않아야 함
        mock_notion.update_achievement_rate.assert_not_called()
        mock_notion.delete_all_pages.assert_not_called()

    def test_happy_path_full_workflow(self, mock_tracker, mock_notion, mock_week,
                                      mock_report, mock_send, mock_logger):
        """정상 경로: 기록 → 삭제 → 백업 → 초기화(2회) → 리포트 전송."""
        self._mock_pages(mock_notion)
        mock_tracker.calculate_per_item_achievement.return_value = []
        mock_tracker.build_achievement_note.return_value = "note"
        mock_notion.update_achievement_rate.return_value = MagicMock(status_code=200)

        import main_with_telegram
        main_with_telegram.main()

        mock_notion.update_achievement_rate.assert_called_once()
        mock_notion.delete_all_pages.assert_called_once()
        mock_notion.move2pastdata.assert_called_once()
        self.assertEqual(mock_notion.reset_database.call_count, 2)  # 루틴 + 약
        mock_send.assert_called_once_with("리포트")

    def test_update_failure_aborts_before_mutation(self, mock_tracker, mock_notion, mock_week,
                                                   mock_report, mock_send, mock_logger):
        """달성률 업데이트 실패 → 백업/초기화 진행 금지 (데이터 보호)."""
        self._mock_pages(mock_notion)
        mock_tracker.calculate_per_item_achievement.return_value = []
        mock_tracker.build_achievement_note.return_value = None
        mock_notion.update_achievement_rate.side_effect = NotionApiError("HTTP 500")

        import main_with_telegram
        with self.assertRaises(SystemExit) as ctx:
            main_with_telegram.main()
        self.assertEqual(ctx.exception.code, 1)
        mock_notion.delete_all_pages.assert_not_called()
        mock_notion.move2pastdata.assert_not_called()
        mock_notion.reset_database.assert_not_called()

    def test_skip_achievement_record_resumes_without_duplicate(self, mock_tracker, mock_notion, mock_week,
                                                               mock_report, mock_send, mock_logger):
        """재실행(--skip-achievement-record): 달성률 행은 다시 만들지 않고 백업·초기화·리포트만."""
        self._mock_pages(mock_notion)
        mock_tracker.calculate_per_item_achievement.return_value = []
        mock_tracker.build_achievement_note.return_value = "note"
        mock_notion.calc_achievement_rate.return_value = 0.5

        import main_with_telegram
        main_with_telegram.main(skip_achievement_record=True)

        mock_notion.update_achievement_rate.assert_not_called()
        mock_notion.calc_achievement_rate.assert_called_once_with(ROUTINE_PAGES)
        mock_notion.move2pastdata.assert_called_once()
        self.assertEqual(mock_notion.reset_database.call_count, 2)
        mock_send.assert_called_once_with("리포트")


class TestMove2PastDataConversion(unittest.TestCase):
    """move2pastdata: 과거 DB에 있는 속성만, 다른 DB의 옵션 id 없이 옮긴다 (2026-12-07 '요일' 400 재발 방지)."""

    TARGET = {"할일": "title", "Mon": "checkbox", "분류": "select", "요일": "multi_select",
              "달성 목표(횟수)": "number", "완료 여부": "formula"}

    @staticmethod
    def _page(**extra):
        props = {
            "할일": {"type": "title", "title": [{"plain_text": "위고비 ", "text": {"content": "위고비 "}},
                                              {"plain_text": "투약", "text": {"content": "투약"}}]},
            "Mon": {"type": "checkbox", "checkbox": True},
            "분류": {"type": "select", "select": {"id": "src-id", "name": "다이어트", "color": "red"}},
            "요일": {"type": "multi_select", "multi_select": [{"id": "src-opt", "name": "일", "color": "default"}]},
            "달성 목표(횟수)": {"type": "number", "number": 1},
            "완료 여부": {"type": "formula", "formula": {"type": "boolean", "boolean": False}},
        }
        props.update(extra)
        return {"id": "p1", "properties": props}

    @patch.object(notion_api, "logger")
    def test_multi_select_and_select_copied_by_name(self, mock_logger):
        [data] = notion_api.convert_pages_for_create([self._page()], self.TARGET)
        props = data["properties"]
        self.assertEqual(props["요일"], {"multi_select": [{"name": "일"}]})
        self.assertEqual(props["분류"], {"select": {"name": "다이어트"}})
        self.assertEqual(props["할일"], {"title": [{"text": {"content": "위고비 투약"}}]})
        self.assertNotIn("완료 여부", props)

    @patch.object(notion_api, "logger")
    def test_property_missing_in_past_db_is_skipped(self, mock_logger):
        page = self._page(**{"같이 안 먹음": {"type": "relation", "relation": [{"id": "r1"}]}})
        target = {k: v for k, v in self.TARGET.items() if k != "요일"}
        [data] = notion_api.convert_pages_for_create([page], target)
        self.assertNotIn("요일", data["properties"])
        self.assertNotIn("같이 안 먹음", data["properties"])
        mock_logger.warning.assert_called_once()

    @patch.object(notion_api, "logger")
    def test_type_mismatch_is_skipped(self, mock_logger):
        target = dict(self.TARGET, 요일="rich_text")
        [data] = notion_api.convert_pages_for_create([self._page()], target)
        self.assertNotIn("요일", data["properties"])

    @patch.object(notion_api, "logger")
    def test_empty_select_becomes_none(self, mock_logger):
        page = self._page(분류={"type": "select", "select": None}, 요일={"type": "multi_select", "multi_select": []})
        [data] = notion_api.convert_pages_for_create([page], self.TARGET)
        self.assertEqual(data["properties"]["분류"], {"select": None})
        self.assertEqual(data["properties"]["요일"], {"multi_select": []})

    @patch.object(notion_api, "create_page")
    @patch.object(notion_api, "get_database_properties")
    @patch.object(notion_api, "logger")
    def test_move2pastdata_reads_target_schema(self, mock_logger, mock_schema, mock_create):
        mock_schema.return_value = self.TARGET
        notion_api.move2pastdata([self._page(), self._page()])
        mock_schema.assert_called_once_with(notion_api.PAST_DATABASE_ID)
        self.assertEqual(mock_create.call_count, 2)


if __name__ == "__main__":
    unittest.main()
