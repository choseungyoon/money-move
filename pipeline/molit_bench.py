"""국토부 실거래 API가 어떤 호출 방식을 견디는지 잰다 (GitHub Actions에서 수동 실행).

2026-12-30: 8개를 동시에 부르자 6.7분 동안 96번 모두 연결 단계에서 시간 초과였다. 차례로 부르면 된다.
그래서 추측하지 않고 잰다: 연결을 새로 맺기/다시 쓰기, gzip 지원, 동시 실행 수 1·2·3·4·6.
결과(2026-12-30): 새 연결 1개씩 11/16 성공·5.2초·분당 7회, 재사용 1개씩 16/16·0.67초·분당 60회,
재사용 동시 6개 72/72·0.64초·분당 302회. gzip 은 지원하지 않는다. → 수집기를 연결 재사용으로 바꿨다(molit.KeepAlive).
주의: 이 값은 API가 불안정하던 시간대(그날 07:30~09:16 UTC, 앞뒤 실행이 전부 연결 시간 초과)에 쟀다.
새 연결의 평소 값은 호출당 약 2.1초이고, 재사용 동시 6개의 실제 수집은 분당 약 1,100회였다(2026-12-31).
단계마다 서로 다른 (지역, 월)을 불러 서버 캐시의 영향을 줄이고, 오류율이 높으면 더 올리지 않는다.
키와 거래 내용은 출력하지 않는다. 결과는 ::notice:: 주석으로 남긴다.
"""
import gzip, http.client, os, statistics, sys, threading, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(__file__))
from sources import molit  # noqa: E402

KEY = os.environ.get("MOLIT_KEY") or sys.exit("MOLIT_KEY 가 없습니다.")
TIMEOUT = int(os.environ.get("BENCH_TIMEOUT", 20))
CODES = ["11110", "11140", "11170", "11200", "11215", "11230", "11260", "11290", "11305", "11320", "11350", "11380",
         "11410", "11440", "11470", "11500", "11530", "11545", "11560", "11590", "11620", "11650", "11680", "11710"]
MONTHS = [f"2023{m:02d}" for m in range(1, 13)] + [f"2024{m:02d}" for m in range(1, 13)]


def url_of(k):
    """k번째 묶음: 매매·전월세를 번갈아, 지역·월은 겹치지 않게."""
    path = (molit.TRADE, molit.RENT)[k % 2]
    q = urllib.parse.urlencode({"serviceKey": KEY, "LAWD_CD": CODES[k % len(CODES)],
                                "DEAL_YMD": MONTHS[(k // len(CODES)) % len(MONTHS)], "pageNo": 1, "numOfRows": molit.PAGE})
    return f"{molit.BASE}/{path}?{q}"


def fresh(url, gz=False):
    """호출마다 새 연결 (지금 수집기가 쓰는 방식)."""
    with urllib.request.urlopen(url, timeout=TIMEOUT) as r:
        return r.read(), ""


_local = threading.local()


def reuse(url, gz=False):
    """스레드마다 연결 하나를 열어 두고 다시 쓴다."""
    u = urllib.parse.urlsplit(url)
    conn = getattr(_local, "conn", None)
    try:
        if conn is None:
            conn = _local.conn = http.client.HTTPSConnection(u.netloc, timeout=TIMEOUT)
        conn.request("GET", f"{u.path}?{u.query}", headers={"Accept-Encoding": "gzip"} if gz else {})
        r = conn.getresponse()
        body = r.read()
        if r.status != 200:
            raise OSError(f"HTTP {r.status}")
        enc = r.getheader("Content-Encoding") or ""
        return (gzip.decompress(body) if enc == "gzip" else body), f"{enc or 'identity'} {len(body)}B"
    except Exception:
        if conn is not None:
            conn.close()
        _local.conn = None
        raise


def stage(name, getter, workers, start, n, gz=False):
    lat, errs, notes = [], [], []
    lock = threading.Lock()

    def one(k):
        time.sleep((k % workers) * 0.3 if k < start + workers else 0)  # 첫 호출은 엇갈려 시작
        t = time.monotonic()
        try:
            body, note = getter(url_of(k), gz)
            molit.parse(body)
            with lock:
                lat.append(time.monotonic() - t); notes.append(note)
        except Exception as e:  # noqa: BLE001
            with lock:
                errs.append(f"{type(e).__name__}: {str(e).replace(KEY, '***')[:60]} ({time.monotonic() - t:.0f}s)")

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, range(start, start + n)))
    wall = time.monotonic() - t0
    med = statistics.median(lat) if lat else float("nan")
    print(f"::notice title={name}::성공 {len(lat)}/{n}, 호출당 중앙값 {med:.2f}s 최대 {max(lat, default=0):.1f}s, "
          f"처리량 분당 {len(lat) / wall * 60:.0f}회, 걸린 시간 {wall:.0f}s"
          + (f", 응답 예 {notes[0]}" if notes and notes[0] else "") + (f", 오류 {errs[:3]}" if errs else ""), flush=True)
    return len(errs) / n


k = 0
for name, getter, workers, n, gz in (("1 새 연결", fresh, 1, 16, False), ("1 연결 재사용", reuse, 1, 16, False),
                                     ("1 재사용+gzip", reuse, 1, 16, True)):
    stage(name, getter, workers, k, n, gz); k += n
for workers in (2, 3, 4, 6):
    time.sleep(TIMEOUT)  # 앞 단계의 영향이 가라앉게
    bad = stage(f"{workers} 재사용+gzip", reuse, workers, k, workers * 12, True); k += workers * 12
    if bad > 0.2:
        print(f"::warning title=중단::동시 {workers}개에서 오류율 {bad:.0%}. 더 올리지 않습니다.", flush=True)
        break
time.sleep(TIMEOUT)
stage("끝난 뒤 1 새 연결", fresh, 1, k, 8)  # 차단이 남는지
