import unittest
from datetime import date
from unittest.mock import MagicMock, Mock, patch

import crawl_news


def make_list_html(items, total=None):
    rows = []
    for idx, title, published_at in items:
        rows.append(
            f"""
            <li class="altlist-webzine-item">
              <div class="altlist-webzine-content">
                <h2 class="altlist-subject">
                  <a href="https://www.boannews.com/news/articleView.html?idxno={idx}">
                    {title}
                  </a>
                </h2>
                <p class="altlist-summary">저장하면 안 되는 목록 요약문</p>
                <div class="altlist-info">
                  <div class="altlist-info-item">기자</div>
                  <div class="altlist-info-item">{published_at}</div>
                </div>
              </div>
            </li>
            """
        )
    return (
        f'<h1>전체기사 총 <strong>{len(items) if total is None else total}</strong>건</h1>'
        f'<article id="section-list"><ul>{"".join(rows)}</ul></article>'
    ).encode()


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, *_):
        return None

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self):
        return FakeCursor(self.rows)


class CrawlNewsTests(unittest.TestCase):
    @patch.dict(
        "os.environ",
        {
            "DB_HOST": "private-db",
            "DB_USER": "user",
            "DB_PASSWORD": "password",
            "DB_NAME": "study",
        },
        clear=True,
    )
    @patch("crawl_news.time.sleep")
    @patch("crawl_news.pymysql.connect")
    def test_db_connection_retries_transient_timeout(self, connect, sleep):
        expected_connection = object()
        connect.side_effect = [
            crawl_news.pymysql.err.OperationalError(2003, "timed out"),
            expected_connection,
        ]

        connection = crawl_news.get_db_connection()

        self.assertIs(connection, expected_connection)
        self.assertEqual(connect.call_count, 2)
        sleep.assert_called_once_with(crawl_news.DB_CONNECT_RETRY_DELAY_SECONDS)

    @patch.dict(
        "os.environ",
        {
            "DB_HOST": "private-db",
            "DB_USER": "user",
            "DB_PASSWORD": "password",
            "DB_NAME": "study",
        },
        clear=True,
    )
    @patch("crawl_news.time.sleep")
    @patch("crawl_news.pymysql.connect")
    def test_db_connection_stops_after_bounded_retries(self, connect, sleep):
        connect.side_effect = crawl_news.pymysql.err.OperationalError(2003, "timed out")

        with self.assertRaises(crawl_news.pymysql.err.OperationalError):
            crawl_news.get_db_connection()

        self.assertEqual(connect.call_count, crawl_news.DB_CONNECT_ATTEMPTS)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [
                crawl_news.DB_CONNECT_RETRY_DELAY_SECONDS,
                crawl_news.DB_CONNECT_RETRY_DELAY_SECONDS * 2,
            ],
        )

    def test_date_range_backfills_after_latest_stored_date(self):
        connection = FakeConnection([{"pub_date": "2026-08-19T12:00:00+09:00"}])

        start_date, end_date = crawl_news.get_boannews_date_range(
            connection, date(2026, 8, 23)
        )

        self.assertEqual(start_date, date(2026, 8, 20))
        self.assertEqual(end_date, date(2026, 8, 23))

    def test_date_range_limits_backfill_to_seven_days(self):
        connection = FakeConnection([{"pub_date": "2026-07-01T12:00:00+09:00"}])

        start_date, _ = crawl_news.get_boannews_date_range(
            connection, date(2026, 8, 23)
        )

        self.assertEqual(start_date, date(2026, 8, 17))

    @patch("crawl_news.requests.Session")
    def test_boannews_list_collects_only_target_dates(self, session_class):
        session = MagicMock()
        session_class.return_value.__enter__.return_value = session
        first_response = Mock(
            content=make_list_html([(1, "누락 보충 기사", "08-22 10:00")]),
            url="https://www.boannews.com/news/articleList.html?sc_sdate=2026-08-22",
        )
        first_response.raise_for_status.return_value = None
        second_response = Mock(
            content=make_list_html([(2, "전날 기사", "08-23 18:00")]),
            url="https://www.boannews.com/news/articleList.html?sc_sdate=2026-08-23",
        )
        second_response.raise_for_status.return_value = None
        session.get.side_effect = [first_response, second_response]

        entries = crawl_news.fetch_boannews_entries(
            date(2026, 8, 22), date(2026, 8, 23)
        )

        self.assertEqual([entry[0] for entry in entries], ["누락 보충 기사", "전날 기사"])
        self.assertNotIn("저장하면 안 되는 목록 요약문", repr(entries))
        self.assertEqual(session.get.call_count, 2)

    @patch("crawl_news.requests.Session")
    def test_boannews_paging_uses_list_referer(self, session_class):
        session = MagicMock()
        session_class.return_value.__enter__.return_value = session
        list_url = "https://www.boannews.com/news/articleList.html?sc_sdate=2026-08-24"
        first_response = Mock(
            content=make_list_html([(1, "첫 페이지 기사", "08-24 10:00")], total=26),
            url=list_url,
        )
        first_response.raise_for_status.return_value = None
        paging_response = Mock()
        paging_response.raise_for_status.return_value = None
        paging_response.json.return_value = {
            "result": "success",
            "msg": "",
            "data": [{
                "idxno": "2", "title": "%EC%B6%94%EA%B0%80+%EA%B8%B0%EC%82%AC",
                "viewDate": "08-24", "viewTime": "11:00",
            }],
        }
        session.get.side_effect = [first_response, paging_response]

        entries = crawl_news.fetch_boannews_entries(date(2026, 8, 24), date(2026, 8, 24))

        self.assertEqual([entry[0] for entry in entries], ["첫 페이지 기사", "추가 기사"])
        paging_headers = session.get.call_args_list[1].kwargs["headers"]
        self.assertEqual(paging_headers["Referer"], list_url)

    @patch("crawl_news.requests.Session")
    def test_boannews_paging_error_includes_server_message(self, session_class):
        session = MagicMock()
        session_class.return_value.__enter__.return_value = session
        first_response = Mock(
            content=make_list_html([(1, "첫 페이지 기사", "08-24 10:00")], total=26),
            url="https://www.boannews.com/news/articleList.html?sc_sdate=2026-08-24",
        )
        first_response.raise_for_status.return_value = None
        paging_response = Mock()
        paging_response.raise_for_status.return_value = None
        paging_response.json.return_value = {"result": "error", "msg": "정상적인 접근이 아닙니다."}
        session.get.side_effect = [first_response, paging_response]

        with self.assertRaisesRegex(RuntimeError, "정상적인 접근이 아닙니다"):
            crawl_news.fetch_boannews_entries(date(2026, 8, 24), date(2026, 8, 24))

    def test_list_date_handles_year_boundary(self):
        parsed = crawl_news.parse_boannews_list_date("12-31 23:50", date(2027, 1, 1))

        self.assertEqual(parsed, date(2026, 12, 31))

    def test_paging_json_keeps_only_metadata(self):
        normalized = crawl_news.normalize_boannews_json_item(
            {
                "idxno": "145000",
                "title": "%ED%8E%98%EC%9D%B4%EC%A7%95+%EA%B8%B0%EC%82%AC",
                "viewDate": "08-23",
                "viewTime": "09:30",
                "body": "저장하면 안 되는 기사 본문",
            },
            date(2026, 8, 24),
        )

        self.assertEqual(
            normalized[:3],
            (
                "페이징 기사",
                "https://www.boannews.com/news/articleView.html?idxno=145000",
                "2026-08-23T09:30:00+09:00",
            ),
        )
        self.assertNotIn("기사 본문", repr(normalized))

    def test_parses_full_iso_and_date_only_boannews_dates(self):
        published_at, published_date = crawl_news.parse_boannews_published_at(
            "2026-08-23 14:25", date(2026, 8, 24)
        )
        self.assertEqual(published_at.isoformat(), "2026-08-23T14:25:00+09:00")
        self.assertEqual(published_date, date(2026, 8, 23))

        date_only_at, date_only_date = crawl_news.parse_boannews_published_at(
            "08-23", date(2026, 8, 24)
        )
        self.assertEqual(date_only_at.isoformat(), "2026-08-23T00:00:00+09:00")
        self.assertEqual(date_only_date, date(2026, 8, 23))


if __name__ == "__main__":
    unittest.main()
