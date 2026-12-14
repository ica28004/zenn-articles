# GPU Exclusive Guard Sample (409 Conflict)

単一GPU / 限られたVRAM環境において、推論・学習・モデル切替などの重い処理が同時実行されてメモリ枯渇（OOM）を起こすのを防ぐための、**排他ロック + `409 Conflict` 応答 + 監視UI** の最小サンプルです。

## ファイル構成

| ファイル | 役割 |
| :--- | :--- |
| `guard.py` | スレッドセーフな単一スロット排他ロックと状態管理（`GpuExclusiveGuard`） |
| `app.py` | FastAPI 最小サーバー（競合時 `409 Conflict` 返却、状態取得 API、`demo.html` 配信） |
| `demo.html` | 外部 CDN・ビルド不要の単体監視 HTML（波形モニター・競合再現・証跡ログ保存） |
| `test_guard.py` | 同時実行・二重解放防止・例外時自動解放・FastAPI 競合応答の `pytest` |
| `build_log.md` | 本サンプル作成時の実測タイムスタンプと所要時間ログ |

## 単体での動かし方

Python 3.10 以上と以下のパッケージが必要です。

```bash
pip install fastapi uvicorn httpx pytest
```

### 1. FastAPI サーバーを起動する

```bash
cd samples/gpu-exclusive-guard
uvicorn app:app --host 127.0.0.1 --port 8000
```

起動後、ブラウザで `http://127.0.0.1:8000/`（または `/demo`）を開くと監視画面が表示されます。

### 2. 自動テスト（`pytest`）を実行する

```bash
pytest -v samples/gpu-exclusive-guard/test_guard.py
```

### 3. API だけで競合（`409 Conflict`）を試す

1つ目のターミナルまたはバックグラウンドで長時間ジョブを走らせた直後に、2つ目のリクエストを送ると `409 Conflict` が返ります。

```bash
curl -X POST http://127.0.0.1:8000/api/jobs/inference -H "Content-Type: application/json" -d "{\"duration_ms\": 2000}"
curl -i -X POST http://127.0.0.1:8000/api/jobs/training -H "Content-Type: application/json" -d "{\"duration_ms\": 1000}"
```

## `demo.html` の開き方

- **API 接続モード（推奨）**: `uvicorn app:app --host 127.0.0.1 --port 8000` を起動した状態で `http://127.0.0.1:8000/` を開きます。画面右上が `API CONNECTED` になり、実際の FastAPI サーバーに対してリクエストと状態ポーリングを行います。
- **スタンドアロン疑似モード**: `demo.html` を直接ブラウザで開いた場合（`file://`）や API に接続できない場合は、自動的に `STANDALONE SIM` へ切り替わり、ブラウザ内の疑似排他ガードで波形・競合・JSON/TXT ログ保存を単体体験できます。

## API エンドポイント一覧

| メソッド・パス | 説明 | 主なステータス |
| :--- | :--- | :--- |
| `GET /` / `GET /demo` | `demo.html` を配信 | `200` |
| `GET /api/status` | ロック状態・実行ID・累計カウンター・直近イベントを取得 | `200` |
| `POST /api/jobs/inference` | 推論ダミー負荷（既定 `duration_ms=800`）を排他実行 | `200` / `409` / `500` |
| `POST /api/jobs/training` | 学習ダミー負荷（既定 `duration_ms=1600`）を排他実行 | `200` / `409` / `500` |
| `POST /api/reset` | 待機中のみカウンターとイベント履歴を初期化 | `200` / `409` |

## 制作環境・進め方

- 使用モデル：`Orchestrator Gemini 4 Neon (High)`（切り出し実装・`pytest` 検証は AI と協働、排他仕様の境界条件・匿名化チェック・最終レビューは人間が担当）
- 実測所要時間：956秒（15分56秒、詳細は `build_log.md` を参照）
