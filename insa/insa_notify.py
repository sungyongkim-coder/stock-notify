"""국내 금융기관과 10대 그룹의 인사 변동을 구글 뉴스 RSS에서 찾아 텔레그램으로 보낸다.

환경변수: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
사용법:   python insa/insa_notify.py            # 수집 후 발송
          python insa/insa_notify.py --dry-run  # 발송하지 않고 화면에 출력
대상 기관은 institutions.json 에서 추가/삭제한다. "정식명|별칭" 형식.
"""
import argparse
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

HERE = Path(__file__).parent
STATE_FILE = HERE / "seen.json"
KST = timezone(timedelta(hours=9))
LOOKBACK = timedelta(hours=48)
STATE_DAYS = 14
SIMILARITY = 0.5
MESSAGE_LIMIT = 3800

QUERY_TERMS = "(인사 OR 선임 OR 내정 OR 임명 OR 취임 OR 승진 OR 연임 OR 사임)"

ROLE = (r"회장|은행장|행장|이사장|사장|대표|CEO|CIO|CFO|CRO|부행장|부사장|전무|상무|본부장|부문장|"
        r"그룹장|센터장|단장|감사(?!의|패|제)|사외이사|사내이사|기금이사|기금운용|임원|총괄|수장|사령탑|부서장|지점장|실장|팀장|부장|책임자|상무보|이사")
CHANGE = r"선임|내정|임명|취임|승진|연임|사임|퇴임|사의|사퇴|발탁|영입|교체|낙점|위촉|물러나|전보|재신임|유임"
HIRED = re.compile(r"영입|내정|발탁|선임|승진|맡긴다|맡는다")
# 말머리 [인사], <인사> 는 그 자체로 인사 발령 기사다.
HEADER = re.compile(r"[\[<【〈(]\s*(?:\S{1,8}\s)?인사\s*[\]>】〉)]|^인사\s*/|"
                    r"(?:그룹|지주|은행|증권|생명|화재|보험|캐피탈|운용|공단|공제회|중앙회)\s*인사$")
PERSONNEL = re.compile(r"(?:임원|정기|조직개편|경영진|부서장|간부|대규모|핀셋|후속)\S*\s*인사(?!이트|말)|인사\s*(?:발령|단행|실시)|조직\s*개편")
NOISE = re.compile(r"인사이트|인사말|인사청탁|채용|신입|신규직원|공채|부고|홍보대사|광고\s*모델|앰배서더|앰버서더|목표가|목표주가|특징주|"
                   r"교체\s*매매|직원몰|이사\s*중\s*선임|뮤지컬|감독|구단|야구|축구|배구|농구|올스타|기아대책|협회장|협의회장|동문회장|주년")
# 발표·확정 전의 중간 과정(후보, 추천, 인선, 예측, 논란)은 보내지 않는다.
PROCESS = re.compile(
    r"후보|숏리스트|롱리스트|공모|추천|물망|유력|거론|하마평|전망|관전\s*포인트|면접|\d파전|인선(?!\s*(?:완료|마무리|마쳐))|"
    r"차기(?![^,…·]{0,12}(?:에|로)\s)|논란|의혹|개입|관여|셈법|시험대|갈림길|기로|고비|승부수|임박|판가름|변수|가닥|수순|"
    r"앞두고|앞둔|연임\s*위해|도전|표류|촉각|안갯속|오리무중|노조|D-\d|[까?]\s*$|[까냐]\s*[\[…]|임하나\s*$")
# 확정된 인사를 다루지만 평가·해설 위주인 기사. 발표 기사가 따로 있으므로 보내지 않는다.
ANALYSIS = re.compile(
    r"과제|쟁점|돋보기|인사추적|이유|[왜號]|역설|어깨|평가|분석|해설|배경|의미|칼럼|사설|기자수첩|포커스|리더십|CEONEWS|Who|"
    r"힘\s*싣|힘\s*실|방점|무게|안정\s*택|청사진|시너지|약진|격차|키운다|굳힐|맡긴다|아니었다|시대|미래|이슈|\[20\d\d\s")
# senior_only 업권(10대 그룹)은 사장급 이상만 알린다.
SENIOR = re.compile(r"(?<!부)(?:사장|행장)|회장|대표이사|대표(?!팀|적|단|작)|CEO|최고경영자|사령탑")
APPOINTED = re.compile(r"(?:회장|행장|사장|대표|이사장|본부장|CEO|CIO)에\s*['‘\"“]?[가-힣]{2,4}")


def load_institutions(path=HERE / "institutions.json"):
    config = json.loads(path.read_text(encoding="utf-8"))
    aliases = []
    for category, entry in config.items():
        for spec in entry["names"]:
            canonical = spec.split("|")[0]
            for alias in spec.split("|"):
                pattern = re.compile(r"(?<![A-Za-z가-힣])" + re.escape(alias), re.IGNORECASE)
                aliases.append((len(alias), pattern, canonical, category))
    # 긴 이름을 먼저 맞춰 'KB금융'이 'KB금융지주'를 가로채지 않게 한다.
    aliases.sort(key=lambda a: -a[0])
    return config, aliases


def match_institution(title, aliases):
    """제목에서 가장 먼저 나오는 대상 기관을 (기관명, 업권)으로 돌려준다."""
    best = None
    for length, pattern, canonical, category in aliases:
        found = pattern.search(title)
        if found and (best is None or found.start() < best[0]):
            best = (found.start(), canonical, category)
    return best and best[1:]


def is_confirmed(title, aliases, senior_only=False):
    """발표·확정된 인사 기사면 True.

    금융기관은 본부장 등 직급과 관계없이 넓게, 10대 그룹(senior_only)은 사장급 이상만 잡는다.
    """
    if senior_only and not SENIOR.search(title):
        return False
    if HEADER.search(title):
        return True
    if NOISE.search(title) or PROCESS.search(title) or ANALYSIS.search(title):
        return False
    has_role = re.search(ROLE, title)
    if PERSONNEL.search(title) or APPOINTED.search(title) or (has_role and re.search(CHANGE, title)):
        return True
    return not senior_only and bool(HIRED.search(title) and people(title, aliases))


SURNAMES = "김이박최정강조윤장임한오서신권황안송류유홍전고문손양배백허남심노곽성차주우구민진지엄원천방공현함변염추도석선설마길위표명기반왕금옥육인맹제모탁국빈"
PERSON = re.compile(rf"(?<![가-힣])([{SURNAMES}][가-힣][^\W\d_에는의을를a-zA-Z])(?=[은는이가을를과와의]?(?![가-힣]))")
NOT_PERSON = {"마지막", "안정에", "성장축", "인사의", "이사회", "이사장", "전문가", "지주사", "금융권", "안정성", "조직원", "전무이", "상무이", "정기적", "공제회", "주주총", "성장성",
              "전담체", "전략적", "신사업", "인공지", "고객사", "임원진", "임원급", "지점장", "이사직", "한국투", "우리금", "신한금", "차세대"}


def people(title, aliases):
    """제목에 나온 사람 이름(3글자)을 추정한다."""
    for _, pattern, _, _ in aliases:
        title = pattern.sub(" ", title)
    return set(PERSON.findall(title)) - NOT_PERSON


def is_repeat(item, earlier, aliases):
    """같은 인사를 다룬 기사가 이미 있으면 True. item/earlier: name, title, at(datetime)."""
    names = people(item["title"], aliases)
    header, senior = HEADER.search(item["title"]), SENIOR.search(item["title"])
    known = set()
    for old in earlier:
        old_names = people(old["title"], aliases)
        known |= old_names
        if old["name"] != item["name"]:
            continue
        age = abs(item["at"] - old["at"])
        if similar(old["title"], item["title"]):
            # '[인사] ○○은행'처럼 제목이 늘 같은 명단은 며칠 뒤 새 발령일 수 있다.
            if not header or names or age < timedelta(days=1):
                return True
        if names & old_names and age < timedelta(days=3):
            return True
        if not header and not names and age < timedelta(days=3):
            return True
        # 같은 날 나온 발령 명단과 그 내용을 풀어 쓴 기사는 하나만 보낸다. 사장급 소식은 따로 알린다.
        if (header or HEADER.search(old["title"])) and age < timedelta(days=1):
            if not senior or SENIOR.search(old["title"]):
                return True
    return bool(names) and names <= known


def bigrams(text):
    text = re.sub(r"[^0-9A-Za-z가-힣]", "", text)
    return {text[i:i + 2] for i in range(len(text) - 1)}


def similar(a, b):
    x, y = bigrams(a), bigrams(b)
    return bool(x and y) and len(x & y) / len(x | y) >= SIMILARITY


def parse_feed(content):
    items = []
    for node in ET.fromstring(content).iter("item"):
        source = (node.findtext("source") or "").strip()
        title = (node.findtext("title") or "").strip()
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].strip()
        published = node.findtext("pubDate")
        if not title or not published:
            continue
        items.append({
            "title": title,
            "source": source,
            "link": (node.findtext("link") or "").strip(),
            "published": parsedate_to_datetime(published),
        })
    return items


def fetch(query):
    for wait in (15, 30, 0):
        response = requests.get(
            "https://news.google.com/rss/search",
            params={"q": query, "hl": "ko", "gl": "KR", "ceid": "KR:ko"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=20,
        )
        if response.status_code != 429:
            break
        time.sleep(wait)  # 요청이 몰리면 잠시 쉬었다가 다시 시도한다.
    response.raise_for_status()
    return parse_feed(response.content)


def collect(config):
    queries = ["\"[인사]\" when:2d"]
    for entry in config.values():
        queries += [f"({q}) {QUERY_TERMS} when:2d" for q in entry["queries"]]
    items, failures = [], 0
    for query in queries:
        try:
            items += fetch(query)
        except (requests.RequestException, ET.ParseError) as error:
            failures += 1
            print(f"수집 실패: {query}: {error}", file=sys.stderr)
        time.sleep(2)
    if failures == len(queries):
        raise SystemExit("모든 뉴스 검색이 실패했습니다.")
    return items


def select_new(items, config, aliases, seen, now):
    """인사 기사만 고르고, 이미 보냈거나 같은 내용인 기사는 뺀다."""
    earlier = [{**s, "at": datetime.fromisoformat(s["at"])} for s in seen]
    found = []
    for item in items:
        if now - item["published"] > LOOKBACK or "블로그" in item["title"] + item["source"]:
            continue
        institution = match_institution(item["title"], aliases)
        if not institution:
            continue
        name, category = institution
        if is_confirmed(item["title"], aliases, config[category].get("senior_only", False)):
            found.append({**item, "name": name, "category": category, "at": item["published"]})
    # 발령 명단([인사]), 일반 기사 순으로, 그 안에서는 인물이 많이 나온 것과 먼저 보도된 것을 고른다.
    found.sort(key=lambda i: (not i["title"].startswith("[인사]"), not HEADER.search(i["title"]),
                              -len(people(i["title"], aliases)), i["published"]))
    chosen = []
    for item in found:
        if not is_repeat(item, earlier + chosen, aliases):
            chosen.append(item)
    return chosen


def build_messages(chosen, categories, now):
    lines = [f"<b>🏦 금융기관·대기업 인사 알림</b> ({now.astimezone(KST):%m/%d %H:%M})"]
    for category in categories:
        group = [c for c in chosen if c["category"] == category]
        if group:
            lines.append(f"\n<b>■ {html.escape(category)}</b>")
        for item in sorted(group, key=lambda c: c["name"]):
            lines.append(
                f"• <b>{html.escape(item['name'])}</b> "
                f"<a href=\"{html.escape(item['link'])}\">{html.escape(item['title'])}</a>"
                f" ({html.escape(item['source'])})"
            )
    messages, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > MESSAGE_LIMIT:
            messages.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    return messages + [current]


def send(token, chat_id, text):
    for wait in (5, 15, 30, None):
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=20,
            )
            break
        except requests.ConnectionError as error:
            # 텔레그램 서버와의 연결이 순간적으로 끊기면 잠시 쉬었다가 다시 보낸다.
            if wait is None:
                raise SystemExit(f"텔레그램 연결 실패: {type(error).__name__}")
            print(f"텔레그램 연결 끊김, {wait}초 뒤 재시도", file=sys.stderr)
            time.sleep(wait)
    if not response.ok:
        # 예외 메시지에는 토큰이 든 주소가 들어가므로 본문만 남긴다.
        raise SystemExit(f"텔레그램 발송 실패 {response.status_code}: {response.text}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    config, aliases = load_institutions()
    seen = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else []
    cutoff = (now - timedelta(days=STATE_DAYS)).isoformat()
    seen = [s for s in seen if s["at"] > cutoff]

    chosen = select_new(collect(config), config, aliases, seen, now)
    print(f"새 인사 소식 {len(chosen)}건")
    if not chosen:
        return
    messages = build_messages(chosen, config, now)
    if args.dry_run:
        print("\n\n".join(messages))
        return
    for message in messages:
        send(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"], message)
        time.sleep(1)
    seen += [{"name": c["name"], "title": c["title"], "at": c["at"].isoformat()} for c in chosen]
    STATE_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
