# 「mDNSプロキシ」_要求仕様

> バージョン: 3 | 更新日時: 2026/12/26 15:45:00

## プロジェクト概要・背景
mDNSはネットワークセグメントを超えないため、各セグメントに配置した「mDNSプロキシ」同士でmDNSテーブルを相互交換し、セグメントを跨いだ名前解決を実現する。

## プロジェクトの目的
各ネットワークセグメントに「mDNSプロキシ」を配置し、相互にmDNSテーブルデータ（各プロキシサーバ自身のホスト名レコードを含む）を交換してセグメント跨ぎのmDNSおよびLLMNR名前解決を提供する。

## 対象プラットフォーム
- ハードウェア: Linuxサーバ（Ubuntu 24.04等）、Raspberry Pi Pico W（WPA3-Personal / WPA2 Wi‑Fi接続対応）、Windows PC
- OS/実行形式: Python 3（Linux systemdサービス / Windows EXE）、MicroPython（Pico W版）
- ライセンス: MIT

## 機能要件
- アーキテクチャ
  - 実装言語: Python 3（Linux / Windows）、MicroPython（Pico W）
  - DB: SQLite3（WALモード対応、Pico W環境ではアトミック保存対応JSON互換DBエンジンを使用）

- データベース構成
  - `static_hosts`: 管理者が `search_hosts.ini` に記載または同期された対象ホスト名（RFC 1123正規化ベース名）および任意の固定IPv4アドレスを保持
  - `self_records`: 自ノード自身のホスト名（`self_ip`）、固定指定（`static`）、および一括mDNS解決（`pure_mdns` / フォールバック）で得られた有効LAN IPv4を保持・更新
  - `other_records`: 外部 mDNSプロキシから認証付き同期で受信したレコードを格納
  - `other_proxies`: 外部 mDNSプロキシの `node_id`（UUID）、IPアドレス、ポート番号、認証トークンを記録・更新
  - `merged_records`: `self_records` と `other_records` をサブネット認識優先度（`1: static` > `2: self` > `3: other`）および最新タイムスタンプでマージした最終レコード

- 設定ファイルと環境変数
  - `search_hosts.ini`
  - `system.ini` および環境変数（環境変数 > INI非空値 > 既定値）
    - 外部 mDNSプロキシエンドポイント（`MDNS_EXTERNAL_PROXIES` / `external_proxies`）
    - 発信トークン接頭語（`MDNS_TOKEN_PREFIX` / `token_prefix`、既定 `mDNSProxy_`）および共有シークレット（`MDNS_PROXY_SHARED_SECRET`）
    - ノード識別ID（`MDNS_NODE_ID` / `node_id`、未指定または空欄時は8文字UUIDを自動生成・永続化）
    - 実行間隔（`MDNS_INTERVAL` / `interval`）、HTTPポート（`MDNS_PORT` / `port`、既定 `53080`）、TTL（`MDNS_TTL` / `ttl`、既定 `120` 秒）、mDNSドメイン（`MDNS_DOMAIN`、既定 `local`）

- ネットワーク／プロトコル
  - mDNS 通信は UDP/5353、Windows単一ラベル解決補完の LLMNR 通信は UDP/5355 を使用し、LAN IP変化時のソケット自動再バインド自己修復を備える
  - プロキシ間のデータ共有は HTTP（既定 TCP/53080）を使用し、全同期エンドポイント（`GET /api/merged-records`, `POST /api/other-records`, `POST /api/static-hosts`）に HMAC-SHA256 署名対応トークン認証を適用

- 動作フロー（実行間隔でループ）
  1. 固定プロキシ同期・整理: `external_proxies` と `other_proxies` を過不足なく同期し、削除済み旧プロキシや自ノード誤登録を除去
  2. TTL減算・期限切れ削除: 期限切れレコードをクリーンアップ
  3. 名前解決（DBロック非保持）: 自ノードホスト名登録（`self_ip`）とバッチmDNSクエリ（2.0秒窓一括解決）をDBトランザクション外で実行し、短時間トランザクションで `self_records` を更新
  4. 双方向データ同期: 認証付き Pull（`GET /api/merged-records`）および Push（`POST /api/other-records`, `POST /api/static-hosts`）を実行し、発祥ノード（`source_type='self'`）レコードの基準TTLを維持
  5. マージ・応答: `merged_records` を更新し、mDNS（ユニキャスト＋マルチキャスト併用）およびLLMNRで応答


## 非機能要件
- 認証・暗号化
  - 当面は「トークンのみ」で認証（発信トークンを HTTP ヘッダ等で送信）
  - 将来的な強化（TLS や有効期限管理）は別途検討（現時点では未導入）

- データ交換フォーマット
  - 決定事項: レコード単位JSON送信（HTTPでJSONペイロード）
  - 実装方法: HTTP（TCP/80）で各レコードをJSON化して送受信し、受信側でother_DBへ反映

- TTL と古いレコード削除
  - TTL 初期値: 120 秒（管理者が system.ini で変更可能）
  - ガベージコレクションは定期実行（実行間隔に紐づく）で TTL 切れのレコードを削除

- 発見方式
  - 固定リスト（システム.ini）＋受動的な発信トークン受信の併用

- 実行間隔・同期頻度
  - デフォルト 30 秒でループ
  - 適応的バックオフは現時点では不要（将来的検討）

- エラーハンドリング
  - 外部プロキシ取得失敗時は「スキップ」して次サイクルへ（エラーは簡易ログに記録）
  - 再試行は次サイクルで行う

- ロギング・監視
  - ログはローカルに簡易記録（ファイル）。リモート監視/集約は不要
  - ログレベルは INFO/ERROR を想定

- 管理インタフェース
  - CLI（対話メニュー）での管理・設定変更を基本とする
  - Web UI / REST 管理 API は現時点では不要

- テスト要件
  - まずは単体テストを実装（主要機能の挙動確認）
  - 統合テストは後段で追加（ネットワーク混在環境での検証）

- パフォーマンス要件
  - サポート想定ホスト数: 100 ホスト
  - DB 上限: 無制限（運用環境に依存、Pico などはストレージ制約に注意）
  - レイテンシ: mDNS の応答特性に準拠すること（実運用での許容は暫定）

- Windows EXE
  - Pico 版と設定互換を保つ
  - 配布形態: インストーラあり（サービス化可）

## セキュリティ注意
- HTTP（TCP/80）＋トークンのみは盗聴・改ざんリスクがあるため、運用ネットワークの信頼性を担保するか、将来的に TLS 導入を推奨する。


以上
