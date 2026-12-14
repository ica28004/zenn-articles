# GPU Exclusive Guard Sample (409 Conflict)

単一 GPU・限られた VRAM 環境において、1 つのバックエンドプロセス内で推論・学習などの重い処理が重なって不安定になるのを防ぐための、**単一スロット排他ロック + `409 Conflict` 即時返却 + 実測ログ再生ビューア**の最小サンプルです（単一ワーカー・単一プロセス前提）。

## ファイル構成（記事との対応）

| ファイル | 役割 | 記事の対応箇所 |
| :--- | :--- | :--- |
| `guard.py` | スレッドセーフな単一スロット排他ロックと状態管理（`GpuExclusiveGuard`、`sys.modules.get("torch")` 回避） | 2-1, 2-2 |
| `app.py` | FastAPI 最小サーバー（同期 `def`、`409 Conflict` 応答、状態 API、`GET /`・`/demo` で `demo.html` 配信） | 2-1, 4-3 |
| `test_guard.py` | 排他ユニット 7 件＋FastAPI 統合 4 件の `pytest`（計 11 件、合否確認用） | 2-3 |
| `measure_real_vram.py` | 実機 GPU/VRAM 計測（`torch.empty` 1024 MiB）と JSONL リプレイログ生成（合否・実測用） | 2-4 |
| `real_vram_log.jsonl` | 実機 GPU（GTX 1660 Ti 6GB）での 9 イベント実測 JSONL ログ | 2-4, 3 |
| `demo.html` | 外部 CDN・ビルド不要の実測 JSONL 再生専用ビューア（API 非連動、ファイル選択・再生・停止のみ） | 3 |
| `build_log.md` | 本サンプル作成時のコマンド実行時刻と実測所要時間ログ | 5-3 |

## 動かし方（`uv` 推奨）

Python 3.10 以上と [`uv`](https://docs.astral.sh/uv/) があれば、環境を汚さずに単体テスト・FastAPI サーバーを試せます（`uv` を使わない場合は `pip install fastapi uvicorn httpx pytest` でも同様に実行できます）。

```bash
cd samples/gpu-exclusive-guard
```

### 1. 自動テスト（`pytest` 11 件）を実行する

```bash
uv run --with fastapi --with httpx --with pytest pytest -v test_guard.py
```

### 2. FastAPI サーバーを起動して `409 Conflict` を試す

```bash
uv run --with fastapi --with uvicorn uvicorn app:app --host 127.0.0.1 --port 8000
```

1 つ目のターミナルで実行時間が長めのリクエストを送った直後に、2 つ目のリクエストを送ると `409 Conflict` が返ります。

```bash
curl -X POST http://127.0.0.1:8000/api/jobs/inference -H "Content-Type: application/json" -d "{\"duration_ms\": 2000}"
curl -i -X POST http://127.0.0.1:8000/api/jobs/training -H "Content-Type: application/json" -d "{\"duration_ms\": 1000}"
```

### 3. 実機 VRAM 計測と `real_vram_log.jsonl` の生成（NVIDIA GPU＋CUDA 版 PyTorch 環境向け）

```bash
python measure_real_vram.py
```

## `demo.html` の開き方（API 非連動・再生専用）

- `demo.html` は `measure_real_vram.py` が出力した実測 JSONL ログ（`real_vram_log.jsonl`）を読み込み、VRAM 波形とイベントを時系列再生する**体験・再生専用ビューア**です（`pytest` や FastAPI の `/api/*` とは連動しません）。
- **ブラウザで `demo.html` を直接開くだけで動作します**（`uvicorn` 起動中の `http://127.0.0.1:8000/` または `/demo` からも同じファイルを配信します）。
- 画面の `LOG REPLAY` 欄から `real_vram_log.jsonl` を選択すると、実測 VRAM 推移・`409` 赤スパイク・`500` 破線・イベントログが時系列再生されます（ブラウザの仕様上ローカルファイルを自動読込できないため、ファイル選択欄を残しています）。

## API エンドポイント一覧

| メソッド・パス | 説明 | 主なステータス |
| :--- | :--- | :--- |
| `GET /` / `GET /demo` | `demo.html`（実測ログ再生ビューア）を配信（不在時は `404`） | `200` / `404` |
| `GET /api/status` | ロック状態・実行 ID・累計カウンター・直近イベントを取得 | `200` |
| `POST /api/jobs/inference` | 推論ダミー負荷（既定 `duration_ms=800`）を排他実行 | `200` / `409` / `500` |
| `POST /api/jobs/training` | 学習ダミー負荷（既定 `duration_ms=1600`）を排他実行 | `200` / `409` / `500` |
| `POST /api/reset` | 待機中のみカウンターとイベント履歴を初期化 | `200` / `409` |

## 制作メモ

- 役割分担：切り出し実装・`pytest` 検証・実測スクリプト作成は AI と協働、排他仕様の境界条件・匿名化チェック・最終レビューは人間が担当。
- 実測所要時間：コマンド実行区間の累計 **1804秒（30分04秒）**（人間の検討・待機区間は未計測。詳細は `build_log.md` を参照）。
