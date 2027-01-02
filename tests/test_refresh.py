"""캐시 재사용 정책, 묶음 단위 교체, 변경 기록, 해제 시차 분석."""
import csv, io, os, sys, tempfile, time, unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "pipeline"))
from sources import molit  # noqa: E402
import cancel_lag  # noqa: E402
from test_molit import FakeGetter, xml  # noqa: E402

NOW = time.mktime((2026, 10, 9, 12, 0, 0, 0, 0, -1))
DAY = 86400


def deal(**kw):
    it = {"aptNm": "A", "umdNm": "대치동", "jibun": "1", "floor": "5", "excluUseAr": "84",
          "dealYear": "2026", "dealMonth": "3", "dealDay": "10", "dealAmount": "100,000"}
    it.update(kw)
    return it


class PolicyTest(unittest.TestCase):
    def test_tiers_by_contract_month_age(self):
        p = molit.RefreshPolicy(now=NOW)
        self.assertEqual(p.age_months("2026-10"), 0)
        self.assertEqual(p.ttl_days("2026-07"), 1)    # 3개월 전: 뜨거운 구간
        self.assertEqual(p.ttl_days("2026-06"), 30)   # 4개월 전: 따뜻한 구간
        self.assertEqual(p.ttl_days("2025-10"), 30)   # 12개월 전
        self.assertEqual(p.ttl_days("2025-09"), 180)  # 13개월 전: 차가운 구간
        self.assertTrue(p.is_fresh("2025-01", NOW - 100 * DAY))
        self.assertFalse(p.is_fresh("2026-08", NOW - 2 * DAY))


class ClientRefreshTest(unittest.TestCase):
    def run_fetch(self, d, routes, ym, cached_days_ago=None):
        g = FakeGetter(routes)
        c = molit.Client("K", cache_dir=d, policy=molit.RefreshPolicy(now=NOW), getter=g,
                         change_log=os.path.join(d, "changes.csv"))
        if cached_days_ago is not None:  # 캐시 파일의 받은 시각을 과거로 돌린다
            for root, _, files in os.walk(d):
                for f in files:
                    if f.endswith(".xml"):
                        os.utime(os.path.join(root, f), (NOW - cached_days_ago * DAY,) * 2)
        items = list(c.items(molit.TRADE, "11680", ym))
        return items, len(g.urls)

    def test_old_month_uses_cache_recent_month_refetches(self):
        with tempfile.TemporaryDirectory() as d:
            r = {("AptTrade", "11680", 1): xml([deal()])}
            self.run_fetch(d, r, "2025-03")
            _, calls = self.run_fetch(d, r, "2025-03", cached_days_ago=60)   # 19개월 전 계약, 60일 전 캐시
            self.assertEqual(calls, 0)
            self.run_fetch(d, r, "2026-08")
            _, calls = self.run_fetch(d, r, "2026-08", cached_days_ago=2)    # 2개월 전 계약, 2일 전 캐시
            self.assertEqual(calls, 1)
            _, calls = self.run_fetch(d, r, "2026-08", cached_days_ago=0.1)  # 같은 날 재실행
            self.assertEqual(calls, 0)

    def test_refetch_replaces_all_pages_and_logs_changes(self):
        with tempfile.TemporaryDirectory() as d:
            many = [deal(dealDay=str(k % 28 + 1), floor=str(k)) for k in range(1001)]
            first = {("AptTrade", "11680", 1): xml(many[:1000], total=1001), ("AptTrade", "11680", 2): xml(many[1000:], total=1001)}
            self.run_fetch(d, first, "2026-08")
            # 다시 받았더니: 1건 해제 표시, 1건 가격 정정, 2건 사라져 999건 → 1페이지로 줄어듦
            again = [dict(x) for x in many[:999]]
            again[0]["cdealType"], again[0]["cdealDay"] = "O", "26.09.01"
            again[1]["dealAmount"] = "99,000"
            second = {("AptTrade", "11680", 1): xml(again, total=999)}
            items, calls = self.run_fetch(d, second, "2026-08", cached_days_ago=3)
            self.assertEqual((len(items), calls), (999, 1))
            self.assertFalse(os.path.exists(os.path.join(d, "RTMSDataSvcAptTrade", "11680_202608_2.xml")))  # 옛 2페이지 삭제
            with open(os.path.join(d, "changes.csv"), encoding="utf-8") as f:
                log = list(csv.DictReader(f))
            self.assertEqual({k: log[-1][k] for k in ("age_months", "old_n", "new_n", "removed", "cancelled", "price_changed")},
                             {"age_months": "2", "old_n": "1001", "new_n": "999", "removed": "2", "cancelled": "1", "price_changed": "1"})

    def test_failed_refetch_keeps_old_cache(self):
        with tempfile.TemporaryDirectory() as d:
            r = {("AptTrade", "11680", 1): xml([deal()])}
            self.run_fetch(d, r, "2026-08")
            self.run_fetch(d, r, "2026-08", cached_days_ago=0)  # 캐시 시각을 실제 시계가 아니라 NOW 로 고정한다
            c = molit.Client("K", cache_dir=d, policy=molit.RefreshPolicy(now=NOW + 3 * DAY), getter=lambda u: xml([], code="22"))
            with self.assertRaises(RuntimeError):
                list(c.items(molit.TRADE, "11680", "2026-08"))
            with open(os.path.join(d, "RTMSDataSvcAptTrade", "11680_202608_1.xml"), "rb") as f:
                self.assertEqual(len(molit.parse(f.read())[0]), 1)


class CancelLagTest(unittest.TestCase):
    def test_parse_day_formats(self):
        for s in ("26.09.01", "20260901", "2026-09-01"):
            self.assertEqual(cancel_lag.parse_day(s), date(2026, 9, 1))
        self.assertIsNone(cancel_lag.parse_day(""))

    def test_lags_and_recommendation(self):
        with tempfile.TemporaryDirectory() as d:
            items = [deal(cdealType="O", cdealDay=f"26.{m:02d}.10") for m in (4, 4, 5, 9)] + [deal()]
            os.makedirs(os.path.join(d, "RTMSDataSvcAptTrade"))
            with open(os.path.join(d, "RTMSDataSvcAptTrade", "11680_202603_1.xml"), "wb") as f:
                f.write(xml(items))
            lags = cancel_lag.cancel_lags(d)
        self.assertEqual(lags, [31, 31, 61, 184])
        self.assertEqual(cancel_lag.recommend(lags, 0.99), 8)  # (184 + 30일) / 30.44 → 8개월


if __name__ == "__main__":
    unittest.main()


GATEWAY_LIMIT = (b"<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
                 b"<returnAuthMsg>LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR</returnAuthMsg>"
                 b"<returnReasonCode>22</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")


class ApiErrorTest(unittest.TestCase):
    def test_gateway_error_format_is_named_and_fatal(self):
        """한도 초과는 resultCode 없이 온다. 예전에는 'API error None: None'으로만 찍혔다."""
        with self.assertRaises(molit.ApiError) as cm:
            molit.parse(GATEWAY_LIMIT)
        self.assertEqual(cm.exception.code, "22")
        self.assertTrue(cm.exception.fatal)
        self.assertIn("LIMITED_NUMBER_OF_SERVICE_REQUESTS", str(cm.exception))

    def test_non_xml_and_ordinary_errors_are_not_fatal(self):
        with self.assertRaises(molit.ApiError) as cm:
            molit.parse(b"<html>502 Bad Gateway")
        self.assertIn("502 Bad Gateway", str(cm.exception))
        self.assertFalse(cm.exception.fatal)
        with self.assertRaises(molit.ApiError) as cm:
            molit.parse(xml([], code="04"))
        self.assertFalse(cm.exception.fatal)


class PrefetchTest(unittest.TestCase):
    MONTHS = ["2026-07", "2026-08"]

    def client(self, d, getter):
        return molit.Client("K", cache_dir=d, policy=molit.RefreshPolicy(now=NOW), getter=getter)

    def test_units_query_shared_code_once(self):
        # 제물포구(28125)는 옛 중구(28110)·동구(28140)가 함께 조회한다
        u = molit.units(["28110", "28140"], ["2026-08"])
        self.assertEqual(len(u), len(set(u)))
        self.assertEqual(sorted({q for _, q, _ in u}), ["28125", "28155"])
        self.assertEqual(len(u), 4)  # 두 코드 × 매매·전월세

    def test_parallel_prefetch_then_fetch_reads_cache_only(self):
        g = FakeGetter({("AptTrade", "11680", 1): xml([deal()])})
        with tempfile.TemporaryDirectory() as d:
            c = self.client(d, g)
            st = molit.prefetch(c, ["11680", "11650"], self.MONTHS, workers=4, log=io.StringIO())
            self.assertEqual(st, {"todo": 8, "done": 8})  # 2지역 × 2개월 × 2 API
            before = len(g.urls)
            molit.fetch(c, ["11680", "11650"], self.MONTHS, os.path.join(d, "out"))
            self.assertEqual(len(g.urls), before)  # 집계 단계는 API를 부르지 않는다
            self.assertEqual(molit.prefetch(c, ["11680", "11650"], self.MONTHS), {"todo": 0, "done": 0})

    def test_budget_exhausted_is_incomplete_and_next_run_resumes(self):
        g = FakeGetter({})
        ticks = iter(range(1000))
        with tempfile.TemporaryDirectory() as d:
            c = self.client(d, g)
            with self.assertRaises(molit.Incomplete):  # 시계가 호출마다 1초씩 간다: 예산 3초면 몇 묶음만 받는다
                molit.prefetch(c, ["11680", "11650"], self.MONTHS, workers=1, budget_sec=3,
                               clock=lambda: next(ticks), log=io.StringIO())
            got = len(g.urls)
            self.assertTrue(0 < got < 8)
            st = molit.prefetch(self.client(d, g), ["11680", "11650"], self.MONTHS, workers=2, log=io.StringIO())
            self.assertEqual(st["done"], 8 - got)  # 받은 묶음은 다시 받지 않는다
            self.assertEqual(len(g.urls), 8)

    def test_quota_error_stops_remaining_units(self):
        calls = []

        def getter(url):
            calls.append(url)
            return xml([]) if len(calls) <= 2 else GATEWAY_LIMIT

        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(molit.ApiError) as cm:
                molit.prefetch(self.client(d, getter), ["11680", "11650"], self.MONTHS, workers=1, log=io.StringIO())
            self.assertEqual(cm.exception.code, "22")
            self.assertEqual(len(calls), 3)  # 한도 초과를 본 뒤로는 부르지 않는다
            self.assertEqual(len([f for _, _, fs in os.walk(d) for f in fs if f.endswith(".xml")]), 2)  # 받은 2묶음은 남는다

    def test_one_failing_unit_does_not_discard_the_rest(self):
        def getter(url):
            if "LAWD_CD=11650" in url and "AptRent" in url and "DEAL_YMD=202608" in url:
                raise OSError("HTTP Error 500")
            return xml([])

        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(RuntimeError, "수집 실패 1묶음.*AptRent 11650 2026-08"):
                molit.prefetch(self.client(d, getter), ["11680", "11650"], self.MONTHS, workers=4, log=io.StringIO())
            self.assertEqual(len([f for _, _, fs in os.walk(d) for f in fs if f.endswith(".xml")]), 7)


class FakeConn:
    """http.client.HTTPSConnection 흉내. script 의 항목을 차례로 쓴다: bytes 는 200 응답, int 는 그 상태 코드, 예외는 던진다."""
    made = []

    def __init__(self, host, timeout=None):
        self.host, self.closed, self.requests = host, False, []
        FakeConn.made.append(self)

    def request(self, method, target):
        self.requests.append(target)
        step = FakeConn.script.pop(0)
        if isinstance(step, Exception):
            raise step
        self.step = step

    def getresponse(self):
        step = self.step

        class R:
            status = step if isinstance(step, int) else 200

            def read(self):
                return b"" if isinstance(step, int) else step
        return R()

    def close(self):
        self.closed = True


class KeepAliveTest(unittest.TestCase):
    URL = "https://apis.data.go.kr/1613000/X/getY?serviceKey=K&LAWD_CD=11680"

    def getter(self, script, retries=4):
        FakeConn.made, FakeConn.script, self.slept = [], list(script), []
        return molit.KeepAlive(retries=retries, connect=FakeConn, sleep=self.slept.append)

    def test_reuses_one_connection_per_thread(self):
        g = self.getter([b"a", b"b", b"c"])
        self.assertEqual([g(self.URL) for _ in range(3)], [b"a", b"b", b"c"])
        self.assertEqual(len(FakeConn.made), 1)
        self.assertEqual(FakeConn.made[0].requests[0], "/1613000/X/getY?serviceKey=K&LAWD_CD=11680")

    def test_stale_reused_connection_reconnects_without_waiting(self):
        # 오래 쉰 연결은 서버가 닫는다: 기다리지 않고 새 연결로 한 번 더
        g = self.getter([b"a", ConnectionResetError("closed"), b"b"])
        self.assertEqual((g(self.URL), g(self.URL)), (b"a", b"b"))
        self.assertEqual(len(FakeConn.made), 2)
        self.assertTrue(FakeConn.made[0].closed)
        self.assertEqual(self.slept, [])

    def test_fresh_connection_failure_backs_off_then_succeeds(self):
        g = self.getter([TimeoutError("timed out"), 500, b"ok"])
        self.assertEqual(g(self.URL), b"ok")
        self.assertEqual(len(self.slept), 2)
        self.assertTrue(2 <= self.slept[0] < 3 and 4 <= self.slept[1] < 5)  # 2초, 4초 + 무작위 1초 미만

    def test_gives_up_after_retries_and_leaves_no_open_connection(self):
        g = self.getter([TimeoutError("timed out")] * 3, retries=3)
        with self.assertRaises(TimeoutError):
            g(self.URL)
        self.assertTrue(all(c.closed for c in FakeConn.made))

    def test_proxy_environment_falls_back_to_urllib(self):
        old = {k: os.environ.pop(k, None) for k in ("HTTPS_PROXY", "https_proxy")}
        try:
            self.assertIsInstance(molit.default_getter(), molit.KeepAlive)
            os.environ["HTTPS_PROXY"] = "http://proxy:3128"
            self.assertIs(molit.default_getter(), molit.http_get)
        finally:
            os.environ.pop("HTTPS_PROXY", None)
            os.environ.update({k: v for k, v in old.items() if v is not None})


class PrefetchGiveUpTest(unittest.TestCase):
    CODES, MONTHS = ["11680", "11650", "11710"], ["2026-05", "2026-06", "2026-07", "2026-08"]  # 24묶음

    def client(self, d, getter):
        return molit.Client("K", cache_dir=d, policy=molit.RefreshPolicy(now=NOW), getter=getter)

    def test_unreachable_api_gives_up_early(self):
        """API에 닿지 않으면 남은 묶음을 재시도하느라 시간을 쓰지 않는다(2026-12-30 에는 77분을 썼다)."""
        calls = []

        def getter(url):
            calls.append(url)
            raise TimeoutError("timed out")

        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(RuntimeError, "수집 실패 5묶음.*19묶음은 시도하지 않음"):
                molit.prefetch(self.client(d, getter), self.CODES, self.MONTHS, workers=1, max_errors=5, log=io.StringIO())
            self.assertEqual(len(calls), 5)

    def test_mostly_working_api_keeps_filling_cache(self):
        """받는 쪽이 더 많으면 실패가 쌓여도 멈추지 않는다: 다음 실행은 실패한 묶음만 받으면 된다."""
        def getter(url):
            if "AptRent" in url and "LAWD_CD=11650" in url:
                raise OSError("HTTP Error 500")
            return xml([])

        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(RuntimeError, r"수집 실패 4묶음\(받은 20묶음은 캐시에 남음\)"):
                molit.prefetch(self.client(d, getter), self.CODES, self.MONTHS, workers=1, max_errors=2, log=io.StringIO())
            self.assertEqual(len([f for _, _, fs in os.walk(d) for f in fs if f.endswith(".xml")]), 20)
