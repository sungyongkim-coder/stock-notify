"""
공모주 청약 추천 텔레그램 알림.

38커뮤니케이션의 수요예측 결과를 확인해 기준을 통과한 종목을 텔레그램으로 보낸다.
기준값은 텔레그램에서 봇에게 명령을 보내 바꾼다 (/도움말 참고).

필요한 환경변수:
  - TELEGRAM_BOT_TOKEN : 텔레그램 봇 토큰
  - TELEGRAM_CHAT_ID   : 알림을 받고 명령을 보낼 chat id (다른 대화방의 명령은 무시)

실행:
  python ipo_notify.py             알림 확인 및 명령 처리
  python ipo_notify.py --dry-run   전송과 저장 없이 화면에만 출력
  python ipo_notify.py --history   성적 계산용 과거 데이터(ipo_history.json)를 새로 만듦

주의: 38커뮤니케이션은 비공식 소스라 화면 구성이 바뀌면 조회가 실패할 수 있다.
"""

import html
import json
import os
import re
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://www.38.co.kr/html/fund/"
HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "ipo_state.json"
HISTORY_FILE = HERE / "ipo_history.json"
KST = timezone(timedelta(hours=9))
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ipo-notify/1.0)"}

DEFAULT_CRITERIA = {"competition": 500.0, "lockup": 5.0, "float": 35.0}
WEEKDAYS = "월화수목금토일"


# ── 조회 ────────────────────────────────────────────────────────────
class OldTlsAdapter(requests.adapters.HTTPAdapter):
    """38커뮤니케이션은 오래된 암호 설정(짧은 DH 키)을 써서 기본 설정으로는 연결되지 않는다.
    이 사이트에만 보안 수준을 한 단계 낮추고, 인증서 검증은 그대로 유지한다."""

    @staticmethod
    def context():
        ctx = ssl.create_default_context()
        ctx.set_ciphers("DEFAULT@SECLEVEL=1")
        return ctx

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, ssl_context=self.context(), **kwargs)

    def proxy_manager_for(self, proxy, **kwargs):
        return super().proxy_manager_for(proxy, ssl_context=self.context(), **kwargs)


SITE = requests.Session()
SITE.headers.update(HEADERS)
SITE.mount("https://www.38.co.kr/", OldTlsAdapter())


def fetch(params: str) -> BeautifulSoup:
    for attempt in range(3):
        try:
            r = SITE.get(BASE + params, timeout=20)
            r.raise_for_status()
            return BeautifulSoup(r.content.decode("cp949", "replace"), "html.parser")
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


def text_of(cell) -> str:
    return re.sub(r"\s+", " ", cell.get_text(" ").replace("\xa0", " ")).strip()


def number(s):
    m = re.search(r"\d[\d,]*(?:\.\d+)?", s or "")
    return float(m.group().replace(",", "")) if m else None


def dates_in(s: str):
    return [date(*map(int, m)) for m in re.findall(r"(\d{4})[./](\d{1,2})[./](\d{1,2})", s or "")]


def list_rows(params: str, summary: str):
    """목록 화면의 (종목번호, 셀 텍스트 목록)."""
    table = fetch(params).find("table", summary=summary)
    if table is None:
        raise RuntimeError(f"'{summary}' 표를 찾지 못했습니다. 화면 구성이 바뀐 것 같습니다.")
    rows = []
    for tr in table.find_all("tr"):
        link = tr.find("a", href=re.compile(r"[?&]no=\d+"))
        if link:
            no = re.search(r"[?&]no=(\d+)", link["href"]).group(1)
            rows.append((no, [text_of(td) for td in tr.find_all("td", recursive=False)]))
    return rows


def forecast_results(page=1):
    """수요예측 결과 목록."""
    out = []
    for no, c in list_rows(f"index.htm?o=r1&page={page}", "수요예측결과"):
        if len(c) < 8:
            continue
        out.append({
            "no": no, "name": c[0], "competition": number(c[5]),
            "lockup": number(c[6]) or 0.0, "lockup_blank": number(c[6]) is None,
            "price": number(c[3]), "brokers": c[7],
        })
    return out


def subscription_schedule():
    """공모주 청약 일정 목록. {종목번호: (이름, 시작일, 종료일, 주간사)}"""
    out = {}
    for no, c in list_rows("index.htm?o=k", "공모주 청약일정"):
        m = re.match(r"(\d{4})\.(\d\d)\.(\d\d)\s*~\s*(\d\d)\.(\d\d)", c[1]) if len(c) > 5 else None
        if m:
            y, m1, d1, m2, d2 = map(int, m.groups())
            out[no] = (c[0], date(y, m1, d1), date(y + (m2 < m1), m2, d2), c[5])
    return out


def columns_swapped(table) -> bool:
    """공모주주의 주식은 상장일에 모두 유통가능하므로, 그 수량이 앞 열에 있으면 열이 바뀐 표다.
    공모주주 묶음에는 매각제한되는 주관사 의무인수분도 섞여 있어 수량이 가장 큰 행으로 판단한다."""
    largest, swapped = 0, False
    for tr in table.find_all("tr"):
        c = [re.sub(r"\s+", "", td.get_text()) for td in tr.find_all("td")]
        label = "".join(c[:3])
        if tr.find("table") or not re.search(r"공모주주|공모주식|신주모집|일반청약자", label):
            continue
        if "우리사주" in label:  # 우리사주는 1년간 매각이 제한된다.
            continue
        for i in range(len(c) - 5):  # 공모 후 주식수, 비율, 앞 열, 비율, 뒤 열, 비율
            shares, first, second = number(c[i]), number(c[i + 2]), number(c[i + 4])
            if shares and shares > max(largest, 1000) and "%" in c[i + 1]:
                if (first == shares and not second) or (second == shares and not first):
                    largest, swapped = shares, first == shares
    return swapped


def float_ratio(soup):
    """'공모 후 유통가능 물량' 표의 합계 행에서 상장일 유통가능 비율(%)을 계산한다.

    합계 행은 [..., 공모 후 주식수, 비율, 매각제한 주식수, 비율, 유통가능 주식수, 비율, ...]
    순서지만 종목마다 표기가 조금씩 다르다. 매각제한과 유통가능의 합이 공모 후 주식수와
    맞거나 두 비율의 합이 100%인 행만 인정하고, 비율은 주식수로 직접 계산한다.
    일부 종목은 유통가능 열이 매각제한 열보다 앞에 온다 (columns_swapped).
    """
    for tr in soup.find_all("tr"):
        if tr.find("table") or "유통가능" not in tr.find_parent("table").get_text():
            continue
        c = [re.sub(r"\s+", "", td.get_text()) for td in tr.find_all("td")]
        if not any(re.search(r"합계|총계|^계$", x) for x in c[:2]):
            continue
        for i in range(len(c) - 3):
            locked, p1, free, p2 = (number(x) for x in c[i:i + 4])
            if None in (locked, p1, free, p2) or max(p1, p2) > 100 or locked + free < 100_000:
                continue
            total = number(c[i - 2]) if i >= 2 else None
            if (total and abs(locked + free - total) < total * 0.001) or abs(p1 + p2 - 100) < 0.2:
                if columns_swapped(tr.find_parent("table")):
                    locked, free = free, locked
                return round(free / (locked + free) * 100, 2)
    return None


def detail(no: str):
    """종목 상세 화면: 일정, 공모가, 유통가능 비율."""
    soup = fetch(f"?o=v&no={no}")
    fields = {}
    for td in soup.find_all("td"):
        if td.find("table"):
            continue
        label = re.sub(r"\s+", "", td.get_text())
        nxt = td.find_next_sibling("td")
        if nxt is not None and 0 < len(label) < 15:
            fields.setdefault(label, text_of(nxt))
    return {
        "market": fields.get("시장구분", ""),
        "industry": fields.get("업종", ""),
        "subscription": dates_in(fields.get("공모청약일")),
        "refund": dates_in(fields.get("환불일")),
        "listing": dates_in(fields.get("상장일")),
        "band": fields.get("희망공모가액", ""),
        "price": number(fields.get("확정공모가")),
        "float": float_ratio(soup),
    }


# ── 판정과 메시지 ───────────────────────────────────────────────────
def check(item, crit):
    """기준별 (이름, 표시값, 통과 여부). 통과 여부 None은 자료 없음."""
    comp, lock, flt = item["competition"], item["lockup"], item.get("float")
    lock_text = f"{lock:g}%" + (" (미기재)" if item.get("lockup_blank") else "")
    return [
        ("기관 경쟁률", f"{comp:,.0f}:1" if comp is not None else "자료 없음",
         None if comp is None else comp >= crit["competition"], f"{crit['competition']:g}:1 이상"),
        ("의무보유확약", lock_text, lock >= crit["lockup"], f"{crit['lockup']:g}% 이상"),
        ("유통가능물량", f"{flt:g}%" if flt is not None else "자료 없음",
         None if flt is None else flt <= crit["float"], f"{crit['float']:g}% 이하"),
    ]


def passes(item, crit) -> bool:
    """유통가능물량 자료가 없으면 나머지로 판정하고 메시지에 표시한다."""
    comp, lock, flt = (r[2] for r in check(item, crit))
    return comp is True and lock and flt is not False


def day(d: date) -> str:
    return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})"


def period(ds) -> str:
    return " ~ ".join(day(d) for d in ds[:2]) if ds else "미정"


def esc(s) -> str:
    return html.escape(str(s), quote=False)


def recommend_message(item, crit) -> str:
    mark = {True: "✅", False: "❌", None: "⚠️"}
    lines = [f"🎯 <b>청약 추천: {esc(item['name'])}</b>"]
    if item["market"] or item["industry"]:
        lines.append(esc(" · ".join(x for x in (item["market"], item["industry"]) if x)))
    lines.append("")
    lines += [f"{mark[ok]} {n} {v} (기준 {c})" for n, v, ok, c in check(item, crit)]
    lines += ["", "<b>일정</b>", f"청약 {period(item['subscription'])}"]
    lines.append(f"환불 {period(item['refund'])}")
    lines.append(f"상장 {period(item['listing'])}")
    lines += ["", f"<b>청약 증권사</b>\n{esc(item['brokers'].replace(',', ', '))}", ""]
    if item["price"]:
        lines.append(f"공모가 {item['price']:,.0f}원 (희망 {esc(item['band'])})")
        lines.append(f"10주 증거금(50%) {item['price'] * 5:,.0f}원")
    lines.append(f'<a href="{BASE}?o=v&amp;no={item["no"]}">상세 보기</a>')
    return "\n".join(lines)


def rejected_line(item, crit) -> str:
    why = ", ".join(f"{n} {v}" for n, v, ok, _ in check(item, crit) if ok is not True)
    return f"• {esc(item['name'])}: {why}"


def criteria_text(crit) -> str:
    return (f"기관 경쟁률 {crit['competition']:g}:1 이상\n"
            f"의무보유확약 {crit['lockup']:g}% 이상\n"
            f"유통가능물량 {crit['float']:g}% 이하")


def past_year(history, today):
    """최근 1년 안에 상장한 종목."""
    since = (today - timedelta(days=365)).isoformat()
    return [h for h in history["items"] if since <= h["listed"] <= today.isoformat()]


def performance(history, crit, today) -> str:
    rows = past_year(history, today)
    hit = sorted((h for h in rows if passes(h, crit)), key=lambda h: h["listed"], reverse=True)
    if not hit:
        return f"최근 1년 상장 {len(rows)}개 중 통과한 종목이 없습니다. 기준이 너무 높을 수 있습니다."

    def summary(xs):
        opens = [x["first_day_open"] for x in xs]
        closes = [x["first_day_close"] for x in xs]
        loss = sum(c < 0 for c in closes)
        return (f"시초가 평균 {sum(opens) / len(xs):+.0f}%, 첫날 종가 평균 "
                f"{sum(closes) / len(xs):+.0f}%, 종가 손실 {loss}개")

    names = ", ".join(h["name"] for h in hit[:5])
    return (f"최근 1년 상장 {len(rows)}개 중 {len(hit)}개 통과 (공모가 대비, 스팩 제외)\n"
            f"통과: {summary(hit)}\n전체: {summary(rows)}\n최근 통과: {esc(names)}")


def report_message(history, crit, today) -> str:
    """매주 보내는 성적 보고."""
    week_ago = (today - timedelta(days=7)).isoformat()
    lines = [f"📊 <b>내 기준 최근 1년 성적</b> ({day(today)})", criteria_text(crit), "",
             performance(history, crit, today), "", "<b>최근 7일 상장</b>"]
    recent = [h for h in past_year(history, today) if h["listed"] > week_ago]
    for h in sorted(recent, key=lambda h: h["listed"]):
        lines.append(f"{'✅ 통과' if passes(h, crit) else '❌ 미달'} {esc(h['name'])}: "
                     f"시초가 {h['first_day_open']:+.0f}%, 종가 {h['first_day_close']:+.0f}%")
    return "\n".join(lines if recent else lines + ["새로 상장한 종목이 없습니다."])


# ── 텔레그램 ────────────────────────────────────────────────────────
class Telegram:
    def __init__(self, dry_run, silent=False):
        self.dry_run = dry_run
        self.silent = silent
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN")
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID")
        if not dry_run and not (self.token and self.chat_id):
            sys.exit("[에러] TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 가 필요합니다.")

    def call(self, method, **payload):
        # 예외 메시지에 토큰이 든 주소가 남지 않도록 직접 처리한다.
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}",
                              json=payload, timeout=20)
            body = r.json()
        except (requests.RequestException, ValueError) as e:
            raise RuntimeError(f"텔레그램 {method} 실패: {type(e).__name__}") from None
        if not body.get("ok"):
            raise RuntimeError(f"텔레그램 {method} 실패: {body.get('description')}")
        return body["result"]

    def send(self, text):
        if self.dry_run:
            print(text + "\n" + "─" * 30)
            return
        self.call("sendMessage", chat_id=self.chat_id, text=text, parse_mode="HTML",
                  disable_web_page_preview=True, disable_notification=self.silent)

    def commands(self, offset):
        """(다음 offset, 내 대화방에서 온 '/' 명령 목록)"""
        if self.dry_run:
            return offset, []
        updates = self.call("getUpdates", offset=offset, allowed_updates=["message"])
        texts = []
        for u in updates:
            offset = u["update_id"] + 1
            m = u.get("message", {})
            if str(m.get("chat", {}).get("id")) == str(self.chat_id):
                texts.append(m.get("text", ""))
        return offset, [t for t in texts if t.startswith("/")]


HELP = """<b>사용할 수 있는 명령</b>
/경쟁률 500  기관 경쟁률 하한
/확약 5  의무보유확약 하한(%)
/유통 35  유통가능물량 상한(%)
/기준  현재 기준과 최근 1년 성적
/일정  앞으로의 청약 일정
/탈락 끄기  기준 미달 종목 알림 끄기 (켜기로 다시 켬)

명령은 다음 확인 때 처리됩니다. 자동 실행이 밀리면 답이 몇 시간 늦을 수 있습니다."""

SETTINGS = {"경쟁률": ("competition", 0, 10000), "확약": ("lockup", 0, 100), "유통": ("float", 0, 100)}


def handle_command(text, state, history, schedule, today):
    parts = text[1:].split() + ["", ""]
    name, arg = parts[0].split("@")[0], parts[1]  # 단체방에서는 '/기준@봇이름' 으로 올 수 있다.
    crit = state["criteria"]
    if name in SETTINGS:
        key, low, high = SETTINGS[name]
        value = number(arg)
        if value is None or arg.startswith("-") or not low <= value <= high:
            return f"{low}에서 {high} 사이의 숫자를 함께 보내 주세요. 예: /{name} {crit[key]:g}"
        crit[key] = value
        return f"기준을 바꿨습니다.\n{criteria_text(crit)}\n\n{performance(history, crit, today)}"
    if name == "기준":
        return f"<b>현재 기준</b>\n{criteria_text(crit)}\n\n{performance(history, crit, today)}"
    if name == "일정":
        rows = sorted((v for v in schedule.values() if v[2] >= today), key=lambda v: v[1])
        lines = [f"• {period(v[1:3])} {esc(v[0])} / {esc(v[3])}" for v in rows]
        return "<b>청약 일정</b>\n" + ("\n".join(lines) or "예정된 청약이 없습니다.")
    if name == "탈락" and arg in ("켜기", "끄기"):
        state["show_rejected"] = arg == "켜기"
        return f"기준 미달 종목 알림을 {'켰' if state['show_rejected'] else '껐'}습니다."
    return HELP


# ── 실행 ────────────────────────────────────────────────────────────
def is_spac(name) -> bool:
    return "스팩" in name


def run(dry_run=False, now=None, tg=None):
    now = now or datetime.now(KST)
    today = now.date()
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    first_run = not state
    state.setdefault("criteria", dict(DEFAULT_CRITERIA))
    state.setdefault("show_rejected", True)
    state.setdefault("update_offset", 0)
    state.setdefault("items", {})
    # 공개 저장소의 예약 실행은 60일간 변경이 없으면 멈춘다. 매주 한 번 값이 바뀌게 둔다.
    state["week"] = today.strftime("%G-W%V")
    history = json.loads(HISTORY_FILE.read_text())
    tg = tg or Telegram(dry_run, silent=not 8 <= now.hour < 22)  # 밤에는 소리 없이 보낸다

    def save():
        if not dry_run:
            STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n")

    schedule = subscription_schedule()
    if update_history(history, now) and not dry_run:
        write_history(history)

    if first_run:
        tg.send(f"🔔 공모주 청약 알림을 시작합니다.\n\n{criteria_text(state['criteria'])}\n\n"
                f"{performance(history, state['criteria'], today)}\n\n{HELP}")

    state["update_offset"], commands = tg.commands(state["update_offset"])
    for text in commands:
        tg.send(handle_command(text, state, history, schedule, today))
        save()

    # 청약이 끝나지 않은 종목만 판정한다. 기준을 낮추면 앞서 탈락한 종목도 다시 추천된다.
    crit, items, rejected = state["criteria"], state["items"], []
    for r in forecast_results():
        plan = schedule.get(r["no"])
        if is_spac(r["name"]) or plan is None or plan[2] < today:
            continue
        seen = items.get(r["no"])
        if (seen and seen["recommended"]) or r["competition"] is None:
            continue
        item = {**r, **detail(r["no"])}
        item["price"] = item["price"] or r["price"]
        item["subscription"] = item["subscription"] or [plan[1], plan[2]]
        ok = passes(item, crit)
        if ok:
            tg.send(recommend_message(item, crit))
        elif not seen:
            rejected.append(rejected_line(item, crit))
        items[r["no"]] = {
            "name": r["name"], "recommended": ok, "brokers": r["brokers"],
            "start": plan[1].isoformat(), "end": plan[2].isoformat(),
            # 청약 전날 이후에 추천했으면 같은 내용을 두 번 보내지 않는다.
            "reminded": ["start"] if ok and plan[1] - timedelta(days=1) <= today else [],
        }
        save()
    if rejected and state["show_rejected"]:
        tg.send("<b>기준 미달 종목</b>\n" + "\n".join(rejected) + "\n\n기준을 바꾸려면 /도움말")

    # 매주 금요일 18시 이후 첫 실행 때 성적을 보고한다. 실행이 밀려도 한 주에 한 번 나간다.
    closed_day = (now - timedelta(hours=18)).date()
    friday = (closed_day - timedelta(days=(closed_day.weekday() - 4) % 7)).isoformat()
    if state.get("last_report", "") < friday:
        tg.send(report_message(history, crit, today))
        state["last_report"] = friday
        save()

    # 추천한 종목의 청약과 상장일 알림. 실행이 몇 시간 밀릴 수 있어 청약은 전날부터 알린다.
    for no, it in list(items.items()):
        if not it["recommended"]:
            if date.fromisoformat(it["end"]) < today:
                del items[no]
            continue
        if no in schedule:  # 일정 변경 반영
            it["start"], it["end"] = (d.isoformat() for d in schedule[no][1:3])
        start, end = date.fromisoformat(it["start"]), date.fromisoformat(it["end"])
        if start - timedelta(days=1) <= today <= end and "start" not in it["reminded"]:
            tg.send(f"📝 <b>{esc(it['name'])}</b> 청약 {period([start, end])}\n{esc(it['brokers'])}")
            it["reminded"].append("start")
            save()
        if today > end:
            listing = detail(no)["listing"]
            if listing and listing[0] <= today:
                if listing[0] == today:
                    tg.send(f"📈 <b>{esc(it['name'])}</b> 오늘 상장합니다.")
                del items[no]
            elif today > end + timedelta(days=60):  # 상장이 취소된 종목 정리
                del items[no]
    save()


def listings(page=1):
    """신규상장 목록에서 첫날 종가까지 나온 종목. {종목번호: 상장일과 공모가 대비 수익률}"""
    out = {}
    for no, c in list_rows(f"index.htm?o=nw&page={page}", "신규상장종목"):
        price, opened, closed = number(c[4]), number(c[6]), number(c[8])
        if is_spac(c[0]) or not (price and opened and closed):
            continue
        out[no] = {
            "listed": dates_in(c[1])[0].isoformat(),
            "first_day_open": round((opened / price - 1) * 100, 1),
            "first_day_close": round((closed / price - 1) * 100, 1),
        }
    return out


def history_item(r, result):
    return {"no": r["no"], "name": r["name"], "competition": r["competition"],
            "lockup": r["lockup"], "float": float_ratio(fetch(f"?o=v&no={r['no']}")), **result}


def write_history(history):
    history["items"].sort(key=lambda h: h["listed"], reverse=True)
    HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=1) + "\n")


def update_history(history, now) -> bool:
    """새로 상장한 종목의 첫날 성적을 더한다. 바뀐 것이 있으면 True."""
    known = {h["no"]: h for h in history["items"]}
    # 상장 당일 값은 장이 끝난 뒤에만 쓴다.
    last_closed = (now - timedelta(hours=16)).date().isoformat()
    new, changed = {}, False
    for no, result in listings().items():
        if result["listed"] > last_closed:
            continue
        if no not in known:
            new[no] = result
        elif any(known[no][k] != v for k, v in result.items()):
            known[no].update(result)
            changed = True
    page = 1
    while new and page <= 5:
        for r in forecast_results(page):
            if r["no"] in new and r["competition"] is not None:
                history["items"].append(history_item(r, new.pop(r["no"])))
                changed = True
        page += 1
    for no in new:
        print(f"[경고] {no}번 종목의 수요예측 결과가 없어 성적에서 뺍니다.", file=sys.stderr)
    return changed


def build_history(pages=6):
    """최근 1년 남짓한 상장 종목의 기준값과 첫날 성적을 처음부터 모은다."""
    with ThreadPoolExecutor(4) as pool:
        results = {no: v for part in pool.map(listings, range(1, pages + 1)) for no, v in part.items()}
        rows = [r for part in pool.map(forecast_results, range(1, pages + 1)) for r in part
                if r["no"] in results and r["competition"] is not None]
        items = list(pool.map(lambda r: history_item(r, results[r["no"]]), rows))
    write_history({"items": items})
    print(f"{len(items)}개 저장, 유통가능물량 없음 {sum(i['float'] is None for i in items)}개")


if __name__ == "__main__":
    if "--history" in sys.argv:
        build_history()
    else:
        run(dry_run="--dry-run" in sys.argv)
