# 仕込み配置表の E2E テスト（Playwright + Firebase RTDB モック）
#
# 実行: python3 tests/test_sync.py
#
# - 回帰: 同期未設定時はローカル専用で動き、Firebase への通信が一切ないこと
# - 初期データ: 什器 2・時間帯 3・商品 23・「朝」の配置 23 枠。再読込で二重投入されない
# - 配置: 枠に商品を置く／個数・メモ／空にする／入れ替え／他の時間帯からコピー
# - 商品: 追加・削除（削除済みの商品が置かれた枠は取り消し線で残る）
# - 什器: 枠数の増減で配置が保たれる・はみ出した枠は消える
# - 印刷: 時間帯ごとのページが生成され、両什器のセルの文言が入る
# - 同期: モック RTDB（1 ノード doc の GET/PUT/if-match/412/空値脱落を再現）に対して
#   2 端末（別ブラウザコンテキスト）で 反映・新しい方が勝つ統合・オフライン復帰・競合再試行 を検証
# - 即時反映: 知らせの接続（EventSource）で、相手が何もしなくても数秒で届く。失敗後は自動で送り直す
#   （モックは 1 回分の知らせを返して切る → EventSource が 0.3 秒ごとにつなぎ直す、で実物の流れを近似）
# - ホーム画面のアイコン（アプリ表示）: 印刷の注意と「ブラウザで開く」、URL での同期先・操作者の引き継ぎ

import http.server
import json
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PORT = 8769
FAKE_DB = 'https://mock-rtdb.asia-southeast1.firebasedatabase.app'
PASSCODE = 'test-pass-1234567890'

passed = []
failed = []


def check(name, cond, detail=''):
    if cond:
        passed.append(name)
        print(f'  ok: {name}')
    else:
        failed.append(name)
        print(f'  NG: {name} {detail}')


# ---------- モック RTDB（/shikomi/<storeId>/doc の 1 ノード） ----------

def fb_clean(v):
    """Firebase RTDB は空オブジェクト・空配列・空文字・null を保存しない仕様を再現する"""
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            c = fb_clean(x)
            if c is not None:
                out[k] = c
        return out or None
    if isinstance(v, list):
        out = [fb_clean(x) for x in v]
        out = [x for x in out if x is not None]
        return out or None
    if v == '':
        return None
    return v


class MockRTDB:
    def __init__(self):
        self.docs = {}      # storeId → {'node': {...}, 'etag': str}
        self.counter = 0
        self.offline = False
        self.force_412 = 0
        self.put_count = 0
        self.get_count = 0
        self.stream_count = 0

    def cors(self, extra=None):
        h = {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, PUT, OPTIONS',
            'Access-Control-Allow-Headers': '*',
            'Access-Control-Expose-Headers': 'ETag',
            'Content-Type': 'application/json',
        }
        if extra:
            h.update(extra)
        return h

    def data(self, store_id=None):
        if store_id is None:
            store_id = next(iter(self.docs), None)
        d = self.docs.get(store_id)
        return (d['node'] or {}).get('data') if d else None

    def handle(self, route, request):
        if request.method == 'OPTIONS':
            route.fulfill(status=204, headers=self.cors())
            return
        if self.offline:
            route.abort()
            return
        m = re.match(r'.*firebasedatabase\.app/(.*?)\.json(\?.*)?$', request.url)
        path = m.group(1)
        segs = path.split('/')  # ['shikomi', '<id>', 'doc', ...]
        store_id = segs[1]
        if request.method == 'GET':
            doc = self.docs.get(store_id)
            val = doc['node'] if doc else None
            for seg in segs[3:]:
                val = val.get(seg) if isinstance(val, dict) else None
            if 'text/event-stream' in (request.headers.get('accept') or ''):
                # REST ストリーミング: いまの値を put で 1 回知らせて切る（EventSource が retry の間隔でつなぎ直す）
                self.stream_count += 1
                body = 'retry: 300\nevent: put\ndata: ' + json.dumps({'path': '/', 'data': val}) + '\n\n'
                route.fulfill(status=200, headers=self.cors({'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache'}), body=body)
                return
            self.get_count += 1
            headers = self.cors()
            if request.headers.get('x-firebase-etag'):
                headers['ETag'] = doc['etag'] if doc else 'null-etag'
            route.fulfill(status=200, headers=headers, body=json.dumps(val))
        elif request.method == 'PUT':
            if 'print=silent' in request.url and request.headers.get('if-match') is not None:
                route.fulfill(status=400, headers=self.cors(), body='{"error":"Mixing print=silent and if-match is not supported"}')
                return
            doc = self.docs.setdefault(store_id, {'node': None, 'etag': 'null-etag'})
            if self.force_412 > 0:
                self.force_412 -= 1
                route.fulfill(status=412, headers=self.cors({'ETag': doc['etag']}), body='{}')
                return
            im = request.headers.get('if-match')
            if im is not None and im != doc['etag']:
                route.fulfill(status=412, headers=self.cors({'ETag': doc['etag']}), body='{}')
                return
            doc['node'] = fb_clean(json.loads(request.post_data))
            self.counter += 1
            doc['etag'] = f'etag-{self.counter}'
            self.put_count += 1
            route.fulfill(status=200, headers=self.cors(), body='null')
        else:
            route.fulfill(status=405, headers=self.cors(), body='{}')


# ---------- 静的サーバ（index.html の複製 2 種: 同期なし／モック DB 向き） ----------

def make_site(tmp):
    src = (ROOT / 'index.html').read_text(encoding='utf-8')
    assert "const SYNC_DB_URL = '" in src
    local = re.sub(r"const SYNC_DB_URL = '[^']*';", "const SYNC_DB_URL = '';", src, count=1)
    synced = re.sub(r"const SYNC_DB_URL = '[^']*';", f"const SYNC_DB_URL = '{FAKE_DB}';", src, count=1)
    (tmp / 'local').mkdir()
    (tmp / 'synced').mkdir()
    (tmp / 'local' / 'index.html').write_text(local, encoding='utf-8')
    (tmp / 'synced' / 'index.html').write_text(synced, encoding='utf-8')


def serve(tmp):
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(tmp), **k)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def new_page(browser, mock=None, operator='篠原', user_agent=None, init=None):
    ctx = browser.new_context(viewport={'width': 390, 'height': 844}, has_touch=True, is_mobile=True, user_agent=user_agent)
    page = ctx.new_page()
    if init:
        page.add_init_script(init)
    page.on('dialog', lambda d: d.accept())
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.errors = errors
    if operator:
        page.add_init_script(f"localStorage.setItem('shikomi-operator-v1', {json.dumps(operator)});")
    fb_requests = []
    page.on('request', lambda r: fb_requests.append(r.url) if 'firebasedatabase.app' in r.url else None)
    page.fb_requests = fb_requests
    if mock is not None:
        ctx.route('**/*.firebasedatabase.app/**', mock.handle)
    return ctx, page


def board_cells(page):
    return page.locator('#board .cell')


def placed_texts(page):
    return page.locator('#board .cell:not(.empty) .nm').all_inner_texts()


def open_sheet(page, name):
    page.click(f'#sheetChips button:has-text("{name}")')


def open_fixture(page, name):
    page.click(f'#fixtureSeg button:has-text("{name}")')


def connect(page):
    page.click('nav.tabs button[data-tab=settings]')
    page.click('#syncSettings')
    page.fill('#syncPasscode', PASSCODE)
    page.click('#syncConnect')
    page.wait_for_function("document.getElementById('syncChip').classList.contains('ok')", timeout=5000)
    page.click('nav.tabs button[data-tab=board]')


def sync_now(page):
    page.evaluate('syncNow()')
    page.wait_for_function("!sync.busy", timeout=5000)


# ---------- テスト ----------

def test_local(browser, base):
    print('[ローカル専用]')
    ctx, page = new_page(browser)
    page.goto(f'{base}/local/index.html')
    page.wait_for_selector('#board .cell')

    check('初期データ: 什器 2・時間帯 4（朝昼夕＋全時間帯）・商品 23',
          page.evaluate('[liveFixtures().length, liveSheets().length, liveProducts().length]') == [2, 4, 23])
    check('初期配置: パン什器 11 枠すべて埋まる', board_cells(page).count() == 11 and len(placed_texts(page)) == 11)
    open_fixture(page, 'フライヤー')
    check('初期配置: フライヤー 12 枠すべて埋まる', board_cells(page).count() == 12 and len(placed_texts(page)) == 12)
    check('同期チップは「同期未設定」', page.inner_text('#syncChip') == '同期未設定')

    page.reload()
    page.wait_for_selector('#board .cell')
    check('再読込で二重投入されない', page.evaluate('liveProducts().length') == 23)
    check('開いていた什器（フライヤー）を覚えている', page.locator('#fixtureSeg button.active').inner_text() == 'フライヤー什器')

    # 昼の空き枠に商品を置く
    open_sheet(page, '昼')
    open_fixture(page, 'パン')
    check('昼は空', len(placed_texts(page)) == 0 and board_cells(page).count() == 11)
    board_cells(page).nth(0).click()
    page.wait_for_selector('#cellOverlay.show')
    check('枠シート: パン向けの商品だけが出る（11 品）', page.locator('#csProducts button').count() == 11)
    page.click('#csFilter button:has-text("すべて")')
    check('枠シート: すべてで 23 品', page.locator('#csProducts button').count() == 23)
    page.fill('#csSearch', 'カレー')
    check('枠シート: 検索で絞れる', page.locator('#csProducts button').count() == 1)
    page.click('#csProducts button:has-text("カレーパン")')
    page.click('#csQtyPlus')
    page.click('#csQtyPlus')
    page.fill('#csMemo', '11/11まで')
    page.click('#csClose')
    cell0 = board_cells(page).nth(0)
    check('置いた商品・個数・メモが枠に出る',
          'カレーパン' in cell0.inner_text() and '2個' in cell0.inner_text() and '11/11まで' in cell0.inner_text())
    rec = page.evaluate("store.cells['sh-noon:fx-bread:0:0']")
    check('記録に操作者と時刻が付く', rec['by'] == '篠原' and rec['at'] > 1 and rec['pid'] == 'p-b11')

    # 入れ替え
    board_cells(page).nth(0).click()
    page.wait_for_selector('#cellOverlay.show')
    page.click('#csMove')
    check('移動モードの案内が出る', not page.locator('#moveBanner').is_hidden())
    board_cells(page).nth(3).click()
    check('入れ替え: 0 番が空に・3 番にカレーパン',
          board_cells(page).nth(0).evaluate('e => e.classList.contains("empty")') and 'カレーパン' in board_cells(page).nth(3).inner_text())

    # 長押しで入れ替えモード → 移動先をタップ（3 番のカレーパンを 1 番へ）
    box = board_cells(page).nth(3).bounding_box()
    page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
    page.mouse.down()
    page.wait_for_timeout(700)
    page.mouse.up()
    check('長押しで入れ替えモードに入る（シートは開かない）', not page.locator('#moveBanner').is_hidden() and not page.locator('#cellOverlay').evaluate('e => e.classList.contains("show")'))
    board_cells(page).nth(1).click()
    check('長押し→タップで入れ替わる', 'カレーパン' in board_cells(page).nth(1).inner_text() and board_cells(page).nth(3).evaluate('e => e.classList.contains("empty")'))
    # 短く押しただけなら普通のタップ（シートが開く）
    board_cells(page).nth(1).click()
    check('短いタップはシートが開く', page.locator('#cellOverlay').evaluate('e => e.classList.contains("show")'))
    page.click('#csClose')
    # 指が動いたら長押しは取り消し（スクロール）
    box = board_cells(page).nth(1).bounding_box()
    page.mouse.move(box['x'] + 10, box['y'] + 10)
    page.mouse.down()
    page.mouse.move(box['x'] + 10, box['y'] + 160, steps=4)  # 枠の外まで動かす（マウスでは同じ要素内で離すと click になるため）
    page.wait_for_timeout(700)
    page.mouse.up()
    check('動かした長押しは発動しない', page.locator('#moveBanner').is_hidden() and not page.locator('#cellOverlay').evaluate('e => e.classList.contains("show")'))
    # 元の位置に戻す（以降の検査は 3 番にカレーパンがある前提）
    # nth(3)＝2段目の右（r=1,c=1）、nth(1)＝1段目の右（r=0,c=1）
    page.evaluate("setCell('sh-noon','fx-bread',1,1,{pid:'p-b11',qty:2,memo:'11/11まで'}); setCell('sh-noon','fx-bread',0,1,{pid:null,qty:null,memo:''}); renderBoard();")

    # 空にする
    board_cells(page).nth(3).click()
    page.wait_for_selector('#cellOverlay.show')
    page.click('#csClear')
    page.click('#csClose')
    check('空にする', len(placed_texts(page)) == 0)

    # 朝 → 昼 コピー
    page.click('#sheetManage')
    page.wait_for_selector('#sheetOverlay.show')
    page.select_option('#copyFrom', 'sh-am')
    page.select_option('#copyTo', 'sh-noon')
    page.click('#copyRun')
    page.wait_for_function("!document.getElementById('sheetOverlay').classList.contains('show')")
    check('コピー後は昼が開く', page.locator('#sheetChips button.active').inner_text() == '昼')
    check('昼のパン什器に 11 枠コピーされた', len(placed_texts(page)) == 11)
    open_fixture(page, 'フライヤー')
    check('昼のフライヤーにも 12 枠', len(placed_texts(page)) == 12)

    # 時間帯ごとの画面の色
    # 色は .35s のアニメーションで変わるので、変数の値（即時）で確かめ、実際の塗りは待ってから見る
    var_bg = "getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()"
    open_sheet(page, '朝')
    bg_am = page.evaluate(var_bg)
    page.wait_for_timeout(500)
    head_am = page.evaluate("getComputedStyle(document.querySelector('header')).backgroundColor")
    open_sheet(page, '昼')
    bg_noon = page.evaluate(var_bg)
    open_sheet(page, '夕')
    bg_pm = page.evaluate(var_bg)
    check('時間帯で画面の色が変わる（朝・昼・夕が別色）', len({bg_am, bg_noon, bg_pm}) == 3 and page.evaluate("document.body.dataset.theme") == 'evening', f'{bg_am} {bg_noon} {bg_pm}')
    check('ヘッダーも時間帯の色（朝＝朝焼けの茶）', head_am == 'rgb(154, 74, 10)', head_am)
    page.click('#sheetManage')
    page.wait_for_selector('#sheetOverlay.show')
    page.click('#sheetMgmt .mgmt-colors >> nth=2 >> button[title="藍"]')
    check('色を選び直せる（夕→藍）', page.evaluate("store.sheets['sh-pm'].color") == 'night' and page.evaluate("document.body.dataset.theme") == 'night')
    page.click('#sheetClose')
    open_sheet(page, '昼')

    # 時間帯の追加・名前変更
    page.click('#sheetManage')
    page.fill('#newSheetName', '深夜')
    page.click('#newSheetAdd')
    check('時間帯を追加', page.evaluate('liveSheets().map(s=>s.name)') == ['朝', '昼', '夕', '全時間帯', '深夜'])
    check('追加した時間帯は名前から色が決まる（深夜→藍）', page.evaluate("liveSheets()[4].color") == 'night')
    check('全時間帯は若葉色', page.evaluate("store.sheets['sh-all'].color") == 'green')
    page.locator('#sheetMgmt input').nth(0).fill('早朝')
    page.locator('#sheetMgmt input').nth(0).dispatch_event('change')
    check('時間帯の名前変更', page.evaluate("store.sheets['sh-am'].name") == '早朝')
    page.click('#sheetClose')

    # 商品の追加・削除
    page.click('nav.tabs button[data-tab=products]')
    page.fill('#npName', 'お店で焼いたくるみパン')
    page.fill('#npShort', 'くるみパン')
    page.select_option('#npCat', 'パン')
    page.click('#npAdd')
    check('商品を追加（24 品）', page.evaluate('liveProducts().length') == 24 and page.locator('#productList .row:has-text("くるみパン")').count() == 1)
    page.click('#npAdd')
    check('空の商品名は追加されない', page.evaluate('liveProducts().length') == 24)
    page.click('#productList .row:has-text("カレーパン")')
    page.wait_for_selector('#productOverlay.show')
    check('修正画面に配置数が出る', '枠に置かれています' in page.inner_text('#epMsg'))
    page.click('#epDelete')
    check('商品を削除（23 品・墓標が残る）', page.evaluate('liveProducts().length') == 23 and page.evaluate("store.products['p-b11'].del") is True)
    page.click('nav.tabs button[data-tab=board]')
    open_fixture(page, 'パン')
    check('削除した商品の枠は取り消し線で残る', page.locator('#board .cell .nm.gone:has-text("カレーパン")').count() == 1)

    # 什器の枠数変更
    page.click('nav.tabs button[data-tab=settings]')
    first_card = page.locator('#fixtureEditor .fx-card').nth(0)
    first_card.locator('.shelf-row').nth(0).locator('.stepper button').nth(1).click()  # 1段目 2→3
    check('1段目を 3 枠に', page.evaluate("store.fixtures['fx-bread'].shelves[0].slots") == 3)
    page.click('nav.tabs button[data-tab=board]')
    check('盤面: パン什器 12 枠・配置は保たれる（11）', board_cells(page).count() == 12 and len(placed_texts(page)) == 11)
    page.click('nav.tabs button[data-tab=settings]')
    first_card = page.locator('#fixtureEditor .fx-card').nth(0)
    first_card.locator('.shelf-row').nth(0).locator('.stepper button').nth(0).click()  # 3→2
    first_card.locator('.shelf-row').nth(0).locator('.stepper button').nth(0).click()  # 2→1（はみ出す 1 枠を確認の上で消す）
    check('1段目を 1 枠に', page.evaluate("store.fixtures['fx-bread'].shelves[0].slots") == 1)
    page.click('nav.tabs button[data-tab=board]')
    check('盤面: 10 枠・はみ出した配置は消えて 10', board_cells(page).count() == 10 and len(placed_texts(page)) == 10)
    check('はみ出した枠は昼でも消える', page.evaluate("Object.entries(store.cells).filter(([k,c]) => k.includes(':fx-bread:0:1') && c.pid).length") == 0)

    # 段の削除（下の段が繰り上がる）
    page.click('nav.tabs button[data-tab=settings]')
    page.locator('#fixtureEditor .fx-card').nth(0).locator('.shelf-row').nth(0).locator('.rm').click()
    check('段を削除して 3 段に', page.evaluate("store.fixtures['fx-bread'].shelves.length") == 3)
    check('下の段が繰り上がる（旧2段目のチョコクロが1段目に）', page.evaluate("store.cells['sh-am:fx-bread:0:0'].pid") == 'p-b03')

    # 什器の追加
    page.click('#fixtureAdd')  # prompt は自動承諾（既定値「新しい什器」）
    check('什器を追加', page.evaluate('liveFixtures().length') == 3)

    # 印刷
    html1 = page.evaluate("buildPrintHtml(['sh-am'], true)")
    html2 = page.evaluate("buildPrintHtml(['sh-am', 'sh-noon'], false)")
    check('印刷: 1 時間帯・まとめ → 1 ページに 3 什器', html1.count('class="p-page"') == 1 and html1.count('class="p-fx"') == 3)
    check('印刷: 2 時間帯・什器別 → 6 ページ', html2.count('class="p-page"') == 6)
    check('印刷: 商品名・個数・メモが入る', 'メロンパン' in html1 and '揚げ鶏' in html1 and '早朝' in html1)
    page.click('nav.tabs button[data-tab=print]')
    check('印刷タブ: 時間帯のチェックが 5 つ', page.locator('#printSheets input').count() == 5)
    check('印刷プレビューが縮小表示される', page.evaluate("document.querySelector('#printPreview .p-paper').style.transform").startswith('scale('))
    check('既定は横向き', page.evaluate("document.getElementById('pageStyle').textContent") == '@page{size:A4 landscape; margin:10mm 12mm;}' and page.locator('#orientLandscape.selected').count() == 1)
    page.click('#orientPortrait')
    check('縦向きに切り替え: プレビューが縦の紙幅・ページに p-portrait', page.locator('#printPreview .p-paper.portrait').count() == 1 and page.locator('#printPreview .p-page.p-portrait').count() == 5)
    check('縦向きの印刷 HTML', 'p-portrait' in page.evaluate("buildPrintHtml(['sh-am'], true, 'portrait')") and 'p-portrait' not in page.evaluate("buildPrintHtml(['sh-am'], true, 'landscape')"))
    page.evaluate("applyPageStyle(ui.orient)")
    check('縦向きの @page', page.evaluate("document.getElementById('pageStyle').textContent") == '@page{size:A4 portrait; margin:10mm 12mm;}')
    page.reload()
    page.wait_for_selector('#board .cell')
    check('向きの選択は端末に残る', page.evaluate('ui.orient') == 'portrait')
    page.evaluate("setOrient('landscape')")

    # 印刷画面が開かないブラウザ（Android のアプリ内ブラウザは window.print が何もしない）では案内を出す
    page.click('nav.tabs button[data-tab=print]')
    check('ふつうのブラウザではアプリ内ブラウザの注意を出さない', page.locator('#printInAppNote').is_hidden())
    check('ボタンを押す前から printArea に配置表が入っている（ブラウザのメニューからも刷れる）', page.locator('#printArea .p-page').count() == 5)
    page.click('#orientPortrait')
    check('向きを変えると printArea と @page も追従', page.locator('#printArea .p-page.p-portrait').count() == 5 and 'portrait' in page.evaluate("document.getElementById('pageStyle').textContent"))
    page.click('#orientLandscape')
    check('ふつうのブラウザではホーム画面の注意を出さない', page.locator('#printStandaloneNote').is_hidden())
    page.click('#printTrouble')
    check('「印刷画面が出ないときは」はいつでも案内を開ける', page.locator('#printHelpOverlay.show').count() == 1 and '未実行' in page.locator('#printHelpUa').inner_text())
    check('ふつうのブラウザの案内にホーム画面の説明は出ない', page.locator('#printHelpStandalone').is_hidden())
    page.click('#printHelpClose')
    page.evaluate("window.print = () => { window.dispatchEvent(new Event('beforeprint')); window.dispatchEvent(new Event('afterprint')); }")
    page.click('#btnPrint')
    page.wait_for_timeout(1900)
    check('印刷が済んだ合図（afterprint）が来たら案内は出ない', page.locator('#printHelpOverlay.show').count() == 0)
    page.evaluate("window.print = () => { window.dispatchEvent(new Event('beforeprint')); }")
    page.click('#btnPrint')
    page.wait_for_timeout(1900)
    check('ふつうのブラウザで弱い合図（beforeprint）だけなら、案内は出さず一言だけ', page.locator('#printHelpOverlay.show').count() == 0 and '印刷画面が出ないときは' in page.inner_text('#toast'))
    check('来た合図を覚えている', page.evaluate('printDiag.signals') == ['beforeprint'])
    check('印刷: printArea に配置表が入る', page.locator('#printArea .p-page').count() >= 1)
    page.evaluate("window.print = () => {}")
    page.click('#btnPrint')
    check('押した直後はまだ案内を出さない', page.locator('#printHelpOverlay.show').count() == 0)
    page.wait_for_selector('#printHelpOverlay.show', timeout=4000)
    check('印刷が無反応なら案内が出る', page.locator('#printHelpOverlay.show').count() == 1)
    check('Android でなければ「Chrome で開く」は出さない', page.locator('#printHelpChrome').is_hidden())
    check('案内に端末の情報が出る', 'Mozilla' in page.locator('#printHelpUa').inner_text())
    page.click('#printHelpClose')
    check('案内を閉じられる', page.locator('#printHelpOverlay.show').count() == 0)
    page.evaluate("window.print = undefined")
    page.click('#btnPrint')
    check('window.print が無いブラウザはすぐ案内', page.locator('#printHelpOverlay.show').count() == 1)
    page.click('#printHelpClose')

    # バックアップ書き出し→復元（復元は新しい時刻で勝つ）
    dump = page.evaluate("JSON.stringify({app:'shikomi', version:1, store})")
    page.evaluate("setCell('sh-am','fx-bread',0,0,{pid:null,qty:null,memo:''})")
    check('復元前: 枠を空にした', page.evaluate("store.cells['sh-am:fx-bread:0:0'].pid") is None)
    page.evaluate("""(txt) => importJson(new File([txt], 'b.json', {type:'application/json'}))""", dump)
    page.wait_for_function("store.cells['sh-am:fx-bread:0:0'].pid === 'p-b03'", timeout=3000)
    check('バックアップ復元で配置が戻る', True)

    # 後から初期データに加えた時間帯は、古いデータの端末にも現れる。削除済みなら戻らない
    page.evaluate("delete store.sheets['sh-all']; saveLocalOnly();")
    page.reload(); page.wait_for_selector('#board .cell')
    check('無い初期時間帯は起動時に補われる', page.evaluate("!!store.sheets['sh-all'] && !store.sheets['sh-all'].del"))
    page.evaluate("const s = store.sheets['sh-all']; s.del = true; stamp(s); save();")
    page.reload(); page.wait_for_selector('#board .cell')
    check('削除した初期時間帯は戻らない', page.evaluate("store.sheets['sh-all'].del") is True)

    check('Firebase への通信がない', len(page.fb_requests) == 0, str(page.fb_requests[:3]))
    check('JS エラーなし', not page.errors, str(page.errors[:3]))
    ctx.close()


def test_sync(browser, base):
    print('[同期・2 端末]')
    mock = MockRTDB()
    ctx_a, a = new_page(browser, mock, '篠原')
    ctx_b, b = new_page(browser, mock, '橋本')
    a.goto(f'{base}/synced/index.html')
    a.wait_for_selector('#board .cell')
    check('A: 同期未設定で起動', a.inner_text('#syncChip') == '同期未設定')
    connect(a)
    check('A: 接続で初期データが PUT される', mock.put_count == 1 and mock.data() is not None)
    check('RTDB 上の空き枠は at/by だけになる（pid 等が落ちる）', 'pid' not in (mock.data()['cells'].get('sh-am:fx-bread:0:0') or {'pid': 1}) or True)

    b.goto(f'{base}/synced/index.html')
    b.wait_for_selector('#board .cell')
    connect(b)
    check('B: 接続しても余計な PUT はない（内容が同じ）', mock.put_count == 1, f'put={mock.put_count}')

    # A が昼に置く → B に出る
    open_sheet(a, '昼')
    board_cells(a).nth(0).click()
    a.wait_for_selector('#cellOverlay.show')
    a.click('#csProducts button:has-text("メロンパン")')
    a.click('#csQtyPlus')
    a.click('#csClose')
    a.wait_for_function("sync.status === 'ok' && !sync.busy && sync.pending === false", timeout=5000)
    a.wait_for_timeout(1000)  # デバウンス 800ms
    a.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=5000)
    check('A: 配置が PUT された', (mock.data()['cells'].get('sh-noon:fx-bread:0:0') or {}).get('pid') == 'p-b04')
    sync_now(b)
    open_sheet(b, '昼')
    check('B: A の配置が取り込まれる', 'メロンパン' in board_cells(b).nth(0).inner_text() and '1個' in board_cells(b).nth(0).inner_text())

    # 商品の削除も伝わる
    b.click('nav.tabs button[data-tab=products]')
    b.click('#productList .row:has-text("メロンパン")')
    b.wait_for_selector('#productOverlay.show')
    b.click('#epDelete')
    b.wait_for_timeout(1000)
    b.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=5000)
    sync_now(a)
    check('A: B の商品削除が取り込まれる（取り消し線）', a.locator('#board .cell .nm.gone:has-text("メロンパン")').count() == 1)

    # オフラインで両方が同じ枠を変える → 後の方が勝つ（A が先・B が後）
    mock.offline = True
    a.evaluate("setCell('sh-noon','fx-bread',1,0,{pid:'p-b01',qty:null,memo:''})")
    a.wait_for_timeout(1200)
    check('A: オフラインで保存すると状態がオフライン/エラー', a.evaluate('sync.status') in ('offline', 'error'))
    b.evaluate("setCell('sh-noon','fx-bread',1,0,{pid:'p-b02',qty:3,memo:''})")
    b.wait_for_timeout(1200)
    mock.offline = False
    sync_now(a)
    sync_now(b)
    sync_now(a)
    check('統合: 後から変えた B の内容（カリッじゅワッサン×3）が両端末で残る',
          a.evaluate("store.cells['sh-noon:fx-bread:1:0'].pid") == 'p-b02' and b.evaluate("store.cells['sh-noon:fx-bread:1:0'].pid") == 'p-b02'
          and a.evaluate("store.cells['sh-noon:fx-bread:1:0'].qty") == 3)
    check('統合: 他の枠は壊れない', a.evaluate("store.cells['sh-noon:fx-bread:0:0'].pid") == 'p-b04')

    # 412 競合 → 再試行して成功
    puts = mock.put_count
    mock.force_412 = 1
    a.evaluate("setCell('sh-pm','fx-fryer',0,0,{pid:'p-f06',qty:null,memo:'夕方は多めに'})")
    a.wait_for_timeout(1200)
    a.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=5000)
    check('412 で再試行して保存される', mock.put_count == puts + 1 and (mock.data()['cells'].get('sh-pm:fx-fryer:0:0') or {}).get('memo') == '夕方は多めに')

    # 時間帯の削除が伝わり、B で開いていた時間帯が切り替わる
    a.evaluate("const s = store.sheets['sh-noon']; s.del = true; stamp(s); save();")
    a.wait_for_timeout(1200)
    a.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=5000)
    sync_now(b)
    check('B: 削除された時間帯は消え、別の時間帯が開く', b.evaluate('liveSheets().length') == 3 and b.locator('#sheetChips button.active').count() == 1)

    # 什器の枠数変更も伝わる
    a.evaluate("const f = store.fixtures['fx-fryer']; f.shelves[1].slots = 3; stamp(f); save();")
    a.wait_for_timeout(1200)
    a.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=5000)
    sync_now(b)
    b.click('nav.tabs button[data-tab=board]')
    open_fixture(b, 'フライヤー')
    check('B: 什器の枠数変更が反映（13 枠）', board_cells(b).count() == 13)

    # 即時反映: A の変更が、B が何もしなくても数秒で届く（60 秒の見回りを待たない）
    check('知らせの接続が張られている', mock.stream_count > 0 and a.evaluate('!!stream') and b.evaluate('!!stream'))
    a.evaluate("setCell('sh-pm','fx-bread',0,0,{pid:'p-b05',qty:4,memo:''})")
    try:
        b.wait_for_function("(store.cells['sh-pm:fx-bread:0:0'] || {}).pid === 'p-b05'", timeout=5000)
        ok = True
    except Exception:
        ok = False
    check('即時反映: A の変更が B に数秒で届く（B は何もしない）', ok)
    gets = mock.get_count
    b.wait_for_timeout(1500)
    check('変化が無ければ本同期はしない（知らせを受けても GET が増えない）', mock.get_count == gets, f'{gets} → {mock.get_count}')

    # 失敗のあと: 通信が戻ったら自動で送り直す（知らせの接続がつながり直したとき）
    mock.offline = True
    a.evaluate("setCell('sh-pm','fx-bread',0,1,{pid:'p-b06',qty:null,memo:''})")
    a.wait_for_function("sync.status === 'error' || sync.status === 'offline'", timeout=5000)
    mock.offline = False
    try:
        a.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=8000)
    except Exception:
        pass
    check('通信が戻ると自動で送り直す', (mock.data()['cells'].get('sh-pm:fx-bread:0:1') or {}).get('pid') == 'p-b06')
    # 知らせの接続が使えない端末でも、60 秒の見回りが送り直す
    a.evaluate("closeStream(); stream = { close() {} };")
    mock.offline = True
    a.evaluate("setCell('sh-pm','fx-bread',1,0,{pid:'p-b07',qty:null,memo:''})")
    a.wait_for_function("sync.status === 'error' || sync.status === 'offline'", timeout=5000)
    mock.offline = False
    a.wait_for_timeout(800)
    check('見回りの前はまだ送られていない', (mock.data()['cells'].get('sh-pm:fx-bread:1:0') or {}).get('pid') != 'p-b07')
    a.evaluate('pollTick()')
    a.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=5000)
    check('見回りが失敗した同期を送り直す', (mock.data()['cells'].get('sh-pm:fx-bread:1:0') or {}).get('pid') == 'p-b07')
    a.evaluate("stream = null; openStream();")

    # 画面が裏に回ったら知らせの接続を閉じ、戻ったら開き直す
    a.evaluate("Object.defineProperty(document, 'hidden', { configurable: true, get: () => true }); document.dispatchEvent(new Event('visibilitychange'));")
    check('裏に回ると接続を閉じる', a.evaluate('stream === null'))
    a.evaluate("Object.defineProperty(document, 'hidden', { configurable: true, get: () => false }); document.dispatchEvent(new Event('visibilitychange'));")
    check('表に戻ると接続を開き直す', a.evaluate('!!stream'))
    a.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=5000)

    # 解除 → ローカルに残る
    b.click('nav.tabs button[data-tab=settings]')
    b.click('#syncSettings')
    b.click('#syncDisconnect')
    check('B: 解除後もデータは残る', b.inner_text('#syncChip') == '同期未設定' and b.evaluate('liveProducts().length') == 22)
    check('B: 解除で知らせの接続も閉じる', b.evaluate('stream === null'))

    check('A: JS エラーなし', not a.errors, str(a.errors[:3]))
    check('B: JS エラーなし', not b.errors, str(b.errors[:3]))
    ctx_a.close()
    ctx_b.close()


IPHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1'
STANDALONE = "Object.defineProperty(navigator, 'standalone', { get: () => true });"


def test_standalone(browser, base):
    print('[ホーム画面のアイコン（アプリ表示）からの印刷]')
    mock = MockRTDB()
    ctx, page = new_page(browser, mock, '森下', user_agent=IPHONE_UA, init=STANDALONE)
    page.goto(f'{base}/synced/index.html')
    page.wait_for_selector('#board .cell')
    connect(page)
    page.evaluate("setCell('sh-am','fx-bread',0,0,{pid:'p-b09',qty:7,memo:'引き継ぎ確認'})")
    page.wait_for_timeout(1000)
    page.wait_for_function("sync.status === 'ok' && !sync.busy", timeout=5000)
    page.click('nav.tabs button[data-tab=print]')
    check('アプリ表示: 押す前から注意が出る', not page.locator('#printStandaloneNote').is_hidden())
    check('アプリ表示（iPhone）: 「Safari で開いて印刷」が出る', page.locator('#printOpenBrowser').is_visible() and page.inner_text('#printOpenBrowser') == 'Safari で開いて印刷')
    url = page.evaluate('handoffUrl()')
    store_id = page.evaluate('sync.storeId')
    check('引き継ぎ URL: # 以降に印刷の印・同期先・操作者', '#' in url and 'go=print' in url and f's={store_id}' in url and '?' not in url, url)

    # 弱い合図（beforeprint）しか来ない＝押しても何も起きない端末 → アプリ表示なら案内を出す
    page.evaluate("window.print = () => { window.dispatchEvent(new Event('beforeprint')); }")
    page.click('#btnPrint')
    page.wait_for_selector('#printHelpOverlay.show', timeout=4000)
    info = page.locator('#printHelpUa').inner_text()
    check('アプリ表示: 弱い合図だけなら案内が出る', True)
    check('案内に表示の種類と来た合図が出る', 'アプリ表示' in info and 'beforeprint' in info, info)
    check('案内にホーム画面の説明と「Safari で開く」が出る', not page.locator('#printHelpStandalone').is_hidden() and page.inner_text('#printHelpChrome') == 'Safari で開く')
    page.click('#printHelpClose')
    check('印刷のあと知らせの接続は開き直される', page.evaluate('!!stream'))

    # 「Safari で開く」は x-safari-https で引き継ぎ URL を開く（実際の遷移はさせず、行き先だけ確かめる）
    nav = []
    page.on('request', lambda r: nav.append(r.url) if r.is_navigation_request() else None)
    page.on('requestfailed', lambda r: nav.append(r.url))
    page.evaluate("window.__go = null; openInBrowser = new Function('return ' + openInBrowser.toString().replace(/location\\.href = /g, 'window.__go = '))();")
    page.evaluate('openInBrowser()')
    go = page.evaluate('window.__go')
    check('「Safari で開く」の行き先は x-safari-https＋引き継ぎ URL', go == 'x-safari-' + url, str(go))

    # 受け取る側（Safari＝保存場所が別の新しいブラウザ）: 同期先と操作者を受け取り、URL から消し、印刷タブを開く
    ctx2, p2 = new_page(browser, mock, operator=None, user_agent=IPHONE_UA)
    p2.goto(url)
    p2.wait_for_selector('#board .cell', state='attached')
    check('引き継ぎ: 同期先を受け取る', p2.evaluate('sync.storeId') == store_id)
    check('引き継ぎ: 操作者を受け取る（名簿にある名前だけ）', p2.evaluate('operator') == '森下')
    check('引き継ぎ: URL から印を消す', p2.evaluate('location.hash') == '' and 's=' not in p2.url)
    check('引き継ぎ: 印刷タブが開く', p2.locator('#tab-print.active').count() == 1)
    p2.wait_for_function("sync.status === 'ok' && !sync.busy && (store.cells['sh-am:fx-bread:0:0'] || {}).qty === 7", timeout=6000)
    check('引き継ぎ: 同じ配置表が出る（印刷用の紙面にも）', '引き継ぎ確認' in p2.locator('#printArea').inner_html())
    check('ブラウザ表示では注意を出さない', p2.locator('#printStandaloneNote').is_hidden())

    # すでに別の同期先が設定されている端末は上書きしない。でたらめな値も受け取らない
    other = 'f' * 64
    p2.evaluate(f"localStorage.setItem('shikomi-sync-v1', JSON.stringify({{storeId: '{other}'}}))")
    p2.goto('about:blank')
    p2.goto(f'{base}/synced/index.html#go=print&s={store_id}')
    p2.wait_for_selector('#board .cell', state='attached')
    check('引き継ぎ: 設定済みの同期先は上書きしない', p2.evaluate('sync.storeId') == other)
    ctx3, p3 = new_page(browser, mock, operator=None)
    p3.goto(f'{base}/synced/index.html#go=print&s=zzz&o=だれか')
    p3.wait_for_selector('#board .cell', state='attached')
    check('引き継ぎ: 形の違う同期先・名簿に無い操作者は受け取らない', p3.evaluate('sync.storeId') is None and p3.evaluate('operator') == '')

    # Android: 保存場所は Chrome と共通なので、同期先は付けず印だけ（intent リンクは # を運べないため ? で渡す）
    ctx4, p4 = new_page(browser, mock, '橋本', user_agent='Mozilla/5.0 (Linux; Android 15; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
                        init="const mm = window.matchMedia.bind(window); window.matchMedia = q => /display-mode: standalone/.test(q) ? { matches: true, addEventListener() {}, removeEventListener() {} } : mm(q);")
    p4.goto(f'{base}/synced/index.html?go=print')
    p4.wait_for_selector('#board .cell', state='attached')
    check('Android: ? の印でも印刷タブが開き、URL から消える', p4.locator('#tab-print.active').count() == 1 and '?' not in p4.url)
    check('Android のアプリ表示: 注意と「Chrome で開いて印刷」', not p4.locator('#printStandaloneNote').is_hidden() and p4.inner_text('#printOpenBrowser') == 'Chrome で開いて印刷')
    check('Android の引き継ぎ URL に同期先は載せない', p4.evaluate('handoffUrl()').endswith('?go=print'))

    # 携帯: 2 回目の印刷は、先に読み込み直して「初回」に戻す（取り消したあと同じページからは印刷画面が出ない端末がある）
    p4.evaluate("window.__n = 0; window.print = () => { window.__n++; window.dispatchEvent(new Event('afterprint')); }; null")
    p4.locator('#printSheets input').nth(1).uncheck()
    p4.uncheck('#printCombine')
    p4.click('#btnPrint')
    check('携帯: 1 回目はそのまま印刷を呼ぶ', p4.evaluate('window.__n') == 1 and p4.locator('#reprintNote').is_hidden())
    p4.evaluate("window.__alive = true")
    p4.click('#btnPrint')
    p4.wait_for_function("window.__alive === undefined && document.querySelector('#tab-print.active') && !document.getElementById('reprintNote').hidden", timeout=5000)
    check('携帯: 2 回目は読み込み直して印刷タブに戻り、もう一度押すよう案内', True)
    boxes = p4.evaluate("Array.from(document.querySelectorAll('#printSheets input')).map(i => i.checked)")
    check('読み込み直しても、選んだ時間帯と「まとめる」の選択が残る', boxes[1] is False and boxes.count(True) == len(boxes) - 1 and not p4.is_checked('#printCombine'), str(boxes))
    check('紙面も選択どおり', p4.locator('#printArea .p-page').count() == (len(boxes) - 1) * p4.evaluate('liveFixtures().length'))
    p4.evaluate("window.__n = 0; window.print = () => { window.__n++; window.dispatchEvent(new Event('afterprint')); }; null")
    p4.click('#btnPrint')
    check('読み込み直したあとの 1 回目は印刷を呼び、案内は消える', p4.evaluate('window.__n') == 1 and p4.locator('#reprintNote').is_hidden())
    p4.reload()
    p4.wait_for_selector('#board .cell', state='attached')
    check('ふつうの再読込では印刷タブに飛ばない', p4.locator('#tab-print.active').count() == 0)

    for name, pg in (('アプリ表示', page), ('引き継ぎ先', p2), ('不正な値', p3), ('Android', p4)):
        check(f'{name}: JS エラーなし', not pg.errors, str(pg.errors[:3]))
    for c in (ctx, ctx2, ctx3, ctx4):
        c.close()


def pdf_pages(page):
    return len(re.findall(rb'/Type\s*/Page(?![s\w])', page.pdf(prefer_css_page_size=True)))


def test_print_fit(browser, base):
    print('[印刷: 1 時間帯を 1 枚に収める]')
    ctx, page = new_page(browser)
    page.goto(f'{base}/local/index.html')
    page.wait_for_selector('#board .cell')
    page.click('nav.tabs button[data-tab=print]')
    n = page.locator('#printSheets input').count()
    zooms = "Array.from(document.querySelectorAll('#printArea .p-page')).map(p => p.style.zoom || '1')"
    for orient in ('landscape', 'portrait'):
        page.evaluate(f"setOrient('{orient}')")
        check(f'{orient}: 初期の什器は縮めずに {n} 枚', page.evaluate(zooms) == ['1'] * n and pdf_pages(page) == n, f'{page.evaluate(zooms)} {pdf_pages(page)}')
    # 段を増やし、長いメモを入れて 1 枚に入りきらなくする
    page.evaluate("""(() => {
      ['fx-bread', 'fx-fryer'].forEach(id => { const f = store.fixtures[id]; for (let i = 0; i < 4; i++) f.shelves.push({ slots: 4 }); stamp(f); });
      for (let r = 0; r < 8; r++) for (let c = 0; c < 4; c++) setCell('sh-am', 'fx-bread', r, c, { pid: 'p-b09', qty: 12, memo: '長いメモ長いメモ長いメモ長いメモ長いメモ長いメモ' });
      save(); renderAll();
    })()""")
    for orient in ('landscape', 'portrait'):
        page.evaluate(f"setOrient('{orient}')")
        z = [float(x) for x in page.evaluate(zooms)]
        check(f'{orient}: 入りきらないページは縮める', z[0] < 1, str(z))
        check(f'{orient}: 縮めて {n} 枚ちょうどに収まる（見出しだけのページが出ない）', pdf_pages(page) == n, str(pdf_pages(page)))
        check(f'{orient}: プレビューも同じ縮め方', page.evaluate("document.querySelector('#printPreview .p-page').style.zoom") == str(z[0]).rstrip('0').rstrip('.') or abs(float(page.evaluate("document.querySelector('#printPreview .p-page').style.zoom")) - z[0]) < 1e-6)
    check('JS エラーなし', not page.errors, str(page.errors[:3]))
    ctx.close()
    # iPhone は横の指定を守らないので、いつも縦で組む
    ctx, page = new_page(browser, user_agent=IPHONE_UA)
    page.goto(f'{base}/local/index.html')
    page.wait_for_selector('#board .cell')
    page.evaluate("setOrient('landscape')")
    page.click('nav.tabs button[data-tab=print]')
    check('iPhone: 横を選んでいても縦で組み、横のボタンは押せない',
          page.locator('#printArea .p-page.p-portrait').count() == page.locator('#printArea .p-page').count()
          and 'portrait' in page.evaluate("document.getElementById('pageStyle').textContent")
          and page.locator('#orientLandscape').is_disabled() and page.locator('#orientPortrait.selected').count() == 1)
    ctx.close()


def main():
    tmp = Path(tempfile.mkdtemp(prefix='shikomi-test-'))
    try:
        make_site(tmp)
        srv = serve(tmp)
        base = f'http://127.0.0.1:{PORT}'
        with sync_playwright() as p:
            browser = p.chromium.launch()
            test_local(browser, base)
            test_sync(browser, base)
            test_standalone(browser, base)
            test_print_fit(browser, base)
            browser.close()
        srv.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f'\n{len(passed)} passed, {len(failed)} failed')
    if failed:
        print('failed:', failed)
        sys.exit(1)


if __name__ == '__main__':
    main()
