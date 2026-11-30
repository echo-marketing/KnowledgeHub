import csv
import io
import json
import os
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

CSV_URL = (
    'https://docs.google.com/spreadsheets/d/e/'
    '2PACX-1vSwUMF9ii0iXgxSgeAw4Yv6frU1AcRauvNumyX76pQPUix8Q_ARMWDyS_CS2H3PFZiKCirFQyWFRbKx/'
    'pub?gid=1848599855&single=true&output=csv'
)

FIELD_MAP = {
    '등록일': 'date',
    '중요도': 'importance',
    '카테고리': 'category',
    '세부 태그': 'tag',
    '지역': 'region',
    '출처': 'source',
    '아티클 제목': 'title',
    '핵심 요약': 'summary',
    'Why it matters / 에코 시사점': 'why',
    '추천 대상': 'audience',
    '열람 구분': 'access',
    '원문 링크': 'link',
    '상태': 'status',
}

# 카테고리 셀에 이모지가 함께 입력되는 경우(예: "📣 광고·마케팅")가 있어,
# 대시보드의 카테고리 메뉴와 정확히 매칭되도록 선행 이모지·기호·공백을 제거한다.
LEADING_EMOJI_RE = re.compile(
    r'^[\U0001F000-\U0001FFFF\u2190-\u2BFF\u2600-\u27BF\uFE0F\u200D\s]+'
)


def clean_category(value: str) -> str:
    return LEADING_EMOJI_RE.sub('', value).strip()


def fetch_csv(url: str) -> str:
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode('utf-8')


def parse_articles(csv_text: str):
    reader = csv.reader(io.StringIO(csv_text))
    rows = [r for r in reader if any(cell.strip() for cell in r)]
    if not rows:
        raise RuntimeError('CSV가 비어 있습니다')

    header_idx = next((i for i, r in enumerate(rows) if '등록일' in r), None)
    if header_idx is None:
        raise RuntimeError("'등록일' 헤더를 찾을 수 없습니다. 게시된 시트가 '아티클 DB' 탭인지 확인하세요.")

    header = rows[header_idx]
    idx = {
        FIELD_MAP[h.strip()]: i
        for i, h in enumerate(header)
        if h.strip() in FIELD_MAP
    }

    articles = []
    for row in rows[header_idx + 1:]:
        def get(key):
            i = idx.get(key)
            return row[i].strip() if i is not None and i < len(row) else ''

        title = get('title')
        if not title:
            continue
        article = {field: get(field) for field in FIELD_MAP.values()}
        article['category'] = clean_category(article['category'])
        articles.append(article)

    return articles


def kst_now_label() -> str:
    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    period = '오전' if now.hour < 12 else '오후'
    hour12 = now.hour % 12
    if hour12 == 0:
        hour12 = 12
    return f'{now:%Y-%m-%d} {period} {hour12}:{now:%M}'


# ---------- 조회수·추천수 스냅샷 (counts.json) ----------
# 방문자 브라우저가 아티클마다 CountAPI를 호출하던 것을(약 600건),
# 여기서 매시간 한 번 모아 counts.json 하나로 저장한다.
COUNTAPI_BASE = 'https://countapi.mileshilliard.com/api/v1'
VIEW_PREFIX = 'echomkt-knowledgehub-'
HELPFUL_PREFIX = 'echomkt-khhelpful-'
HELPFUL_CANCEL_PREFIX = 'echomkt-khhelpful-cancel-'
COUNTS_FILE = 'counts.json'


def hash_id(title: str) -> str:
    """template.html의 hashId()와 똑같은 값을 만든다 (JS 32비트 정수 연산 재현)."""
    h = 0
    data = title.encode('utf-16-le')
    for i in range(0, len(data), 2):
        h = (h * 31 + (data[i] | (data[i + 1] << 8))) & 0xFFFFFFFF
    if h >= 0x80000000:
        h -= 0x100000000
    n = abs(h)
    digits = '0123456789abcdefghijklmnopqrstuvwxyz'
    out = ''
    while True:
        n, r = divmod(n, 36)
        out = digits[r] + out
        if n == 0:
            break
    return 'a' + out


def countapi_get(key: str):
    """값을 돌려준다. 아직 없는 키는 0, 요청 실패는 None."""
    url = f'{COUNTAPI_BASE}/get/{key}'
    for _ in range(3):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=15) as resp:
                return int(json.loads(resp.read().decode('utf-8')).get('value') or 0)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 0
        except Exception:
            pass
    return None


def load_previous_counts():
    try:
        with open(COUNTS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {'views': {}, 'helpful': {}}


def build_counts(articles):
    prev = load_previous_counts()
    ids = sorted({hash_id(a['title']) for a in articles})

    keys = []
    for i in ids:
        keys += [VIEW_PREFIX + i, HELPFUL_PREFIX + i, HELPFUL_CANCEL_PREFIX + i]
    with ThreadPoolExecutor(max_workers=16) as pool:
        values = dict(zip(keys, pool.map(countapi_get, keys)))

    def pick(key, old):
        # 카운터는 늘기만 하므로, 실패했거나 더 작게 오면 이전 값을 유지
        v = values.get(key)
        return max(v if v is not None else 0, old or 0)

    views, helpful, failed = {}, {}, 0
    for i in ids:
        old_h = prev.get('helpful', {}).get(i, {})
        views[i] = pick(VIEW_PREFIX + i, prev.get('views', {}).get(i))
        helpful[i] = {
            'plus': pick(HELPFUL_PREFIX + i, old_h.get('plus')),
            'minus': pick(HELPFUL_CANCEL_PREFIX + i, old_h.get('minus')),
        }
    failed = sum(1 for v in values.values() if v is None)

    with open(COUNTS_FILE, 'w', encoding='utf-8') as f:
        json.dump({'updated': kst_now_label(), 'views': views, 'helpful': helpful},
                  f, ensure_ascii=False, separators=(',', ':'))
    print(f'counts.json 생성: 아티클 {len(ids)}건, 요청 실패 {failed}건(이전 값 유지)')


def main():
    csv_text = fetch_csv(CSV_URL)
    articles = parse_articles(csv_text)

    with open('template.html', 'r', encoding='utf-8') as f:
        template = f.read()

    html = template.replace(
        '__ARTICLES_JSON__',
        json.dumps(articles, ensure_ascii=False, indent=2),
    )
    html = html.replace('__LAST_SYNCED__', kst_now_label())

    with open('index.html', 'w', encoding='utf-8') as f:
        f.write(html)

    print(f'{len(articles)}건의 아티클로 index.html을 생성했습니다.')

    # 숫자 수집이 실패해도 index.html 갱신은 그대로 진행되도록 분리
    try:
        build_counts(articles)
    except Exception as e:
        print(f'counts.json 생성 실패(이번 회차는 건너뜀): {e}')


if __name__ == '__main__':
    main()
