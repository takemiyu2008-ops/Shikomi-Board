# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## プロジェクト概要

コンビニ店舗の**店内調理の什器（フライヤー・ベーカリー）に、どの段のどこに何を置くか**を携帯で管理するアプリ。
手書きの配置メモをやめ、スタッフ全員が同じ配置表を見て、A4 横で印刷もできる。

- `index.html` 1ファイルのアプリ（GitHub Pages で公開。現金管理アプリ・仕入台帳と同じ作り。仕入台帳 `~/work/仕入台帳/` から同期・印刷の仕組みを移植）
- `tests/test_sync.py` … Playwright E2E（モック RTDB・2 端末・知らせの接続・アプリ表示からの印刷と引き継ぎ）
- `database.rules.json` / `.firebaserc` … Firebase プロジェクト `shikomi-sync` のルール
- `SETUP.md` … 管理者向けの初回設定手順

タブは「配置／商品／印刷／設定」。ヘッダーに開いている時間帯・最終変更、同期チップ、操作者チップ。

## アーキテクチャ

### 概念
- **什器（fixture）**: 段の並び。各段に枠数 1〜4（`shelves:[{slots:n}]`）。種類 `cat`（パン／フライヤー／その他）を持ち、枠をタップしたとき同じ種類の商品を先に出す
- **時間帯（sheet）**: 配置表の束（朝・昼・夕など）。追加・名前変更・並び替え・削除・他の時間帯からのコピー。`color` で画面の色（`THEMES`: morning/noon/evening/night/green/plain）。未設定なら `guessTheme(name)` が名前から決める（朝→朝焼け、昼→空、夕→茜、夜→藍）。`applyTheme` が CSS 変数（--bg/--head/--accent/--board…）を差し替える。印刷は時間帯名だけ色を付ける
- **商品（product）**: `name`（正式名）と `short`（枠に出す短い表示名）と `cat`
- **枠（cell）**: キー `"<sheetId>:<fixtureId>:<段>:<枠>"`（0 始まり）。値 `{pid, qty, memo, at, by}`。空き枠は `pid:null`

初期データ `SEED`（2026-11-08 の什器写真から）: パン什器 2/2/3/4・フライヤー什器 4/2/2/4・時間帯 朝昼夕＋全時間帯（独立した 4 枚目・若葉色）・商品 23 品・「朝」に写真どおりの配置。
`addMissingSeeds` が起動時と同期後に「まだ一度も現れていない初期の什器・時間帯・商品」を足す（後から SEED に加えたものを稼働中の端末にも出すため）。墓標があるものは戻らない。
初期データの更新時刻は `SEED_AT = 1` で、どの端末の編集（`Date.now()`）よりも古いので、統合で必ず編集が勝つ。ID は固定（`fx-bread` / `sh-am` / `p-b01` …）なので複数端末がそれぞれ初期投入しても衝突しない。

### データモデル（状態スナップショット型・項目ごとに新しい方が勝つ）
```
store = { version, fixtures:{id→…}, products:{id→…}, sheets:{id→…}, cells:{key→…} }
```
- どの項目も `at`（更新時刻）と `by`（操作者）を持つ。変更は `stamp(obj)` で打つ
- 削除は墓標（`del:true`）で残す。削除済みの商品が置かれた枠は取り消し線で表示し、タップで差し替える
- `mergeStore(local, remote)`: 4 つの表それぞれでキーごとに `at` の大きい方（同時刻なら remote）。冪等・順序非依存
- `normalizeStore` は RTDB が落とす空値（空オブジェクト・空文字・null）を補完する。比較は `storeSig`（キー順を揃えた JSON）
- 履歴は持たない（仕入台帳のイベント追記型とは違う）。「昨日に戻したい」は JSON バックアップの復元で対応（復元側の `at` を今の時刻に打ち直して必ず勝たせる）
- localStorage キーは `shikomi-` 接頭辞（`shikomi-v1` / `shikomi-operator-v1` / `shikomi-sync-v1` / `shikomi-ui-v1`）

### 什器の編集の副作用
- 枠数を減らす・段を削除するとき、はみ出す枠に商品があれば confirm → `clearCells` で全時間帯ぶん空にする
- 段の削除は下の段の配置を 1 段ずつ繰り上げる（`removeShelf`）

### クラウド同期（Firebase Realtime Database / REST のみ）
仕入台帳の `syncMonth` を 1 ノード用に単純化したもの。
- パス `/shikomi/<storeId>/doc`（`{meta:{rev,at}, data: store}`）。`storeId = SHA-256('shikomi-store:' + パスコード)`
- `syncDoc`: GET（ETag 付き）→ `mergeStore` → 違えば if-match PUT → 412 なら再取得して 3 回まで再試行。800ms デバウンス、`online`・`visibilitychange` で同期
- **即時の知らせ**（2026-12-08「反映が遅い」への対処。それまでは 60 秒の見回りだけで最長 1 分待った）: `openStream` が `new EventSource(docUrl('/meta'))` で RTDB の REST ストリーミングを聞き、`put`／`patch` で届いた `rev` を `sync.remoteRev` に置く → `checkRemote` が `sync.lastRev` と違えば `syncNow`（知らせは一度使ったら捨てる＝古い知らせで同期を繰り返さない。自分の PUT の知らせは `lastRev` と一致するので何もしない）。画面が表にある間だけ張る（裏では `closeStream`）。本番で実測 1.2〜1.4 秒（うち 0.8 秒はデバウンス）
- **60 秒の見回り `pollTick` は保険**として残す。前回の同期が失敗したまま（`syncFailed`）なら相手側に変化が無くても送り直し、閉じてしまった知らせの接続も開き直す。知らせの接続がつながり直したとき（`onopen`）も、失敗していれば送り直す
- **別の Firebase プロジェクト `shikomi-sync`**（RTDB のルールはプロジェクトに 1 つで、デプロイで丸ごと上書きされるため、現金管理・予約台帳・仕入台帳とは分ける）。Spark 無料枠で足りる

### 印刷
- 画面には出さない `#printArea` に `buildPrintHtml(sheetIds, combine)` を流し込んで `window.print()`。`@page{size:A4 landscape}`
- 1 時間帯＝1 ページ。`combine` で全什器を 1 ページに。**用紙の向き** `ui.orient`（landscape／portrait・端末に保存）: 横は什器を左右に並べ、縦は `.p-portrait` で上下に積み枠を少し低くして A4 縦 1 ページに収める（2 什器×4 段で高さ約 872px／1047px）。`@page` は CSS に書かず、印刷直前に `applyPageStyle` が `#pageStyle` へ書き込む（後から向きを変えられるようにするため）
- 画面のプレビューは同じ HTML を幅 273mm で組み、`transform: scale()` で縮小
- **印刷画面が開かない端末への案内**（2026-11-17 Android で「押しても反応しない」）: LINE などのアプリ内ブラウザ（WebView）は `window.print()` が何もしない。`printWithFallback` が `beforeprint`／`afterprint`／`blur`／`visibilitychange` を 1.5 秒待ち、どれも来なければ `#printHelpOverlay`（Chrome で開く intent リンク・URL コピー）を出す。UA でアプリ内ブラウザと分かるとき（`isInAppBrowser`）は印刷タブに先に注意を出す。プリンターが一覧に出ないのは Android 側の印刷サービスの問題で、コードでは直せない（説明文で案内）
- **ホーム画面のアイコン（アプリ表示）で「押しても何も起きない・案内も出ない」**（2026-12-08 iPhone・Android。**真因は実機未確認**。アプリ表示では `window.print()` が効かない端末がある、という見立て）への対処:
  - `isStandalone`（`navigator.standalone`／`display-mode`）のとき、印刷タブに `#printStandaloneNote` と「Safari／Chrome で開いて印刷」（`openInBrowser`）を先に出す。iPhone は `x-safari-https://`、Android は Chrome の intent リンク
  - iPhone はアプリ表示と Safari で localStorage が別。`handoffUrl` が同期先（storeId）・操作者・`go=print` を URL の `#` 以降に付け、起動時の `takeHandoff` が受け取ってすぐ URL から消す。同期先は未設定の端末だけが受け取る（上書きしない）。Android は保存場所が共通で、intent リンクは `#` を運べないので `?go=print` だけ
  - `printWithFallback` は**強い合図（`afterprint`・画面が裏に回る）だけを「開いた」とみなす**。`beforeprint`／`blur` は印刷画面が出なくても来る端末があるので決め手にしない。1.5 秒後に強い合図が無ければ、合図ゼロ・アプリ表示・アプリ内ブラウザなら案内を出し、ふつうのブラウザで弱い合図だけなら toast のみ（iPhone の Safari は印刷画面が出ている間 `afterprint` が来ないので、案内を出すと誤報になる）
  - 「印刷画面が出ないときは」ボタン（`#printTrouble`）を常設。案内の端末情報に表示の種類と来た合図（`printDiag.signals`）を出す → 直らなければこの写真で真因を確定する
  - 印刷の間は知らせの接続を閉じる（Safari に「EventSource がつながっていると `window.print()` が動かない」という古い報告があるため）
  - 次の手（未着手）: 配置表を画像にして共有メニューから刷る方式
- **1 時間帯を必ず 1 枚に**（2026-12-08 主の実機: 1 ページ目に見出しだけ・2 ページ目に配置表、と分かれた。紙面が 1 枚の高さを超えると什器のかたまりごと次ページへ送られる）: `renderPrintPreview` がプレビュー（紙と同じ組み幅）で各ページの高さを測り、`PAGE_FIT` の高さ（横 176mm／縦 258mm＝刷れる高さから端末差の余白を引いた値）を超えるページに `zoom` を掛ける。`fillPrintArea(html, scales, orient)` は紙面のページ幅も組み幅に固定する。iPhone・iPad は横の指定を守らないので `printOrient` が常に縦を返し、横のボタンは押せない。実機の余白しだいでまだ分かれるなら `PAGE_FIT` の高さを下げる
- **2 回目の印刷が出ない**（2026-12-08 主の実機。Safari・Chrome に切り替えると 1 回目は印刷できるが、取り消してもう一度押すと印刷画面が出ない。ブラウザ側の連続印刷よけと見ている＝推測）: 携帯（`isMobile`）では 2 回目以降の `doPrint` が `reloadForReprint` でページを読み込み直し、`resumeReprint` が印刷タブ・時間帯の選択・「まとめる」を戻して「もう一度押してください」（`#reprintNote`）を出す。パソコンは 2 回目もそのまま `window.print()`
- `fillPrintArea` が `#printArea` と `@page` を**常に最新に保つ**（プレビューを描くたび）。ボタンが効かない端末でも、ブラウザのメニュー（Chrome の ︙→共有→印刷）から同じ配置表が刷れるようにするため。Android の原因は実機未確認（2026-11-17 時点。店の Wi-Fi 未接続でプリンターが出ない線が有力）

## 技術方針（ユーザーと合意済みの制約）

- 単一の `index.html` に HTML / CSS / JS をすべてインラインで書く。ビルドツール・外部依存・CDN は使わない（Firebase も SDK を使わず REST + fetch のみ）
- ドラッグ＆ドロップは使わない。入れ替えは**枠を長押し（450ms・`attachLongPress`、10px 動いたら取り消し）→ 移動先をタップ**。枠シートの「別の枠と入れ替え」でも同じモードに入る。長押しで盤面を描き直すため、直後の click は `longPress.fired` で無視し、次の pointerdown で必ず印を消す
- UI は日本語。操作者は `OPERATORS` の固定名簿

## 実行方法

```bash
open index.html                      # ブラウザで開くだけ（同期は SYNC_DB_URL が空なら無効）
python3 tests/test_sync.py           # E2E（Playwright。モック RTDB。2 端末）
firebase deploy --only database      # ルールの反映（SETUP.md 参照。Firebase コンソールに貼ってもよい）
```
