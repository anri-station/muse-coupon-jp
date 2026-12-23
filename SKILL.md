---
name: coupon-check
description: 飲食・コンビニチェーンの期間限定クーポンや半額キャンペーンを公開RSSから毎日チェックし、使えるものがある時だけ通知する仕組みを作る・回す。Use when the user wants a daily coupon/discount check for restaurant or convenience-store chains, or asks to set up, tune, or debug such a check.
---

# Coupon Check（毎晩クーポンチェック）

公開RSS（Google News検索フィード＋PR TIMES企業別フィード）からクーポン候補を
スクリプトで収集・スコアリング・重複排除し、新規の有力候補がある時だけ
エージェントが公式確認して通知する。収集側はLLM不使用でトークン消費ゼロ、
「変化なしは無音終了」が原則。

## 構成
- `scripts/coupon_check.py` — 収集・判定・既出排除・レポート書き出し（標準ライブラリのみ）
- `scripts/config.json` — 対象チェーン、検索クエリ、閾値、通知上限
- 実行すると同フォルダに `state.json`（既出ID）と `reports/latest.json` を書く
- レポート形式: `{job, seq, ts, status: ok|match|error, summary, detail}`
  - `match`: `detail.notify` に通知候補（最大5件、チェーン毎1件）
  - `ok`: 新規の有力候補なし → 何も通知しない
  - `error`: 全フィード取得失敗

## 手順
1. 対象チェーンをユーザーと決める（生活圏＋よく行く全国チェーン。10〜15件が目安）。
   `scripts/config.json` の `chains` / `google_news_queries` を合わせる。
   PR TIMESで配信している企業は `prtimes_company_ids` に会社IDを足す
   （リリースURL `prtimes.jp/main/html/rd/p/000000123.000045678.html` の後半が会社ID）。
2. スモークテスト: `python3 scripts/coupon_check.py --self-test`（6ケースPASSを確認）。
3. 試作実行: スクリプトを作業フォルダ（例 `~/workspace/coupon-check/`）へコピーして
   1回実行し、候補の質を見る。2回目が `status: ok` になること（既出排除）も確認する。
4. 定期実行はスクリプト側に寄せる（VPSのsystemd timer、cron等。毎日夕方16時頃が目安）。
   エージェント側は既存の巡回・定期タスクで `reports/latest.json` の `seq` 差分だけ読み、
   `match` の時だけ候補を公式ページ／プレスリリースで期限・条件・アプリ必須を確認して通知する。
   期限切れ・確認できない候補は通知しない。`error` やレポートが30時間以上古い場合は異常として報告する。
5. 本番の定期実行開始（timer有効化・巡回への配線）はユーザーの承認後。

## スコアリングの考え方（configで調整）
- 半額 +50 / 無料・1+1 +40 / 300円引き級 +40 / 30%OFF級 +40 / クーポン +25
- 抽選・当たる・おみくじ・応募は減点、値上げ・閉店・決算は大幅減点
- 期限切れは除外、期限2日以内は加点。閾値初期値45（50円引き程度は通知しない）

## ガードレール
- 公開RSSのみ。ログイン必須ページやアプリ内クーポンの取得はしない。
- 取得間隔を守る（configの `request_interval_sec`、初期値1秒）。429やブロックはハードストップ。
- 候補は「通知候補」であって確定情報ではない。通知前に必ず公式で裏を取る。
- 対象チェーンや閾値の変更はユーザーの指示があった時のみ。
