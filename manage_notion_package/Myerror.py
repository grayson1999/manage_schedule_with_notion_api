class Achieve_update_error(Exception):
    def __str__(self):
        return "달성률 업데이트 중 오류가 발생했습니다."

class NotionApiError(Exception):
    """Notion API 호출 최종 실패 (재시도 소진 후 발생)"""
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code
